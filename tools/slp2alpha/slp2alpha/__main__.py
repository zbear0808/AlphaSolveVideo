"""Command line: python -m slp2alpha {info,render,bench} ... (python3 on macOS and Linux, py on Windows)"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import camera, config, gecko, locate, runner, shyguy, slp, solve, stages, validate


def cmd_info(args) -> int:
    status = 0
    for path in args.replays:
        try:
            r = slp.read_replay(path)
        except (OSError, slp.ReplayError) as e:
            print(f"{Path(path).name}: error: {e}", file=sys.stderr)
            status = 2
            continue
        ok = "supported" if stages.is_supported(r.stage_id) else "NOT supported (no background codes)"
        tags = [f"P{port + 1} {text!r}" for port, text in enumerate(r.nametags) if text is not None]
        print(f"{Path(path).name}: replay v{r.version}, {stages.stage_name(r.stage_id)} (id {r.stage_id}, {ok}), "
              f"frames {r.first_frame}..{r.last_frame} ({r.game_frames / 60:.1f} s)"
              + (f", name tags {', '.join(tags)}" if tags else ""))
    return status


def _sample_cpu(pid: int, delay: float, out: dict) -> None:
    """Best-effort snapshot of per-thread CPU use and scheduling priority (App Nap shows as low priority).
    macOS only: it reads `ps -M`."""
    time.sleep(delay)
    try:
        rows = subprocess.run(["ps", "-M", "-p", str(pid)], capture_output=True, encoding="utf-8", errors="replace",
                              timeout=10).stdout
        threads = []
        for line in rows.splitlines()[1:]:
            parts = line.split()
            # thread rows: [USER PID TT] %CPU STAT PRI STIME UTIME [COMMAND]; take the %CPU/STAT/PRI triple
            for i in range(len(parts) - 2):
                try:
                    cpu = float(parts[i])
                except ValueError:
                    continue
                if parts[i + 1][:1].isalpha() and parts[i + 2][:1].isdigit():
                    threads.append((cpu, parts[i + 2]))
                    break
        threads.sort(reverse=True)
        out["busiest_threads"] = [f"{c:.0f}% (pri {p})" for c, p in threads[:4]]
        out["process_cpu"] = subprocess.run(["ps", "-o", "%cpu=", "-p", str(pid)], capture_output=True,
                                            encoding="utf-8", errors="replace", timeout=10).stdout.strip()
    except Exception as e:  # sampling is best effort
        out["error"] = str(e)


def cmd_bench(args) -> int:
    """M0: measure unthrottled emulation speed of a Dolphin build on this machine."""
    replay = slp.read_replay(args.replay)
    iso = locate.find_iso(args.iso)
    codes = gecko.load_codes(*(locate.RESOURCES / f for f in config.CODE_FILES))
    enabled = []
    if args.flicker:
        enabled = config.FLICKER_CODES + stages.BACKGROUND_CODES.get(replay.stage_id, [])
    enabled += args.code

    work = Path(tempfile.mkdtemp(prefix="slp2alpha-bench-"))
    user, logs = work / "user", work / "logs"
    engine = runner.engine_of(Path(args.dolphin))
    dump = config.dump_dir_for(engine, user, work / "dump")
    config.write_user_dir(user, codes, enabled=enabled, scale=args.scale, record=args.record,
                          fastmem=args.fastmem, video_backend=args.backend, debug_logging=args.debug,
                          engine=engine, cpu_thread=args.dual_core)
    comm = work / "comm.json"
    stop_at = min(replay.last_frame, replay.first_frame + int(args.max_game_seconds * 60))
    config.write_comm(comm, args.replay, end_frame=stop_at + 1)

    cpu: dict = {}
    load_before = os.getloadavg() if hasattr(os, "getloadavg") else None  # not on Windows

    def on_start(proc):
        if sys.platform == "darwin":
            threading.Thread(target=_sample_cpu, args=(proc.pid, args.cpu_sample_after, cpu), daemon=True).start()

    print(f"Benchmark: {Path(args.dolphin).name} ({engine}) | replay {Path(args.replay).name} "
          f"({stages.stage_name(replay.stage_id)}, playing to frame {stop_at}) | "
          f"record={args.record} flicker={args.flicker} scale={args.scale}x | work dir {work}")
    res = runner.run_dolphin(Path(args.dolphin), iso, comm, user, dump, logs, stop_at_frame=stop_at,
                             max_seconds=args.time_limit, boot_timeout=args.boot_timeout, on_start=on_start,
                             extra_args=args.extra_arg)
    fields_per_frame = 2 if args.flicker else 1
    report = {
        "dolphin": str(args.dolphin),
        "engine": engine,
        "reason": res.reason,
        "returncode": res.returncode,
        "boot_seconds": round(res.boot_seconds, 1) if res.boot_seconds else None,
        "frames": f"{res.first_frame}..{res.last_frame}",
        "game_fps": round(res.game_fps, 1) if res.game_fps else None,
        "emulation_speed_S": round(res.game_fps * fields_per_frame / 60, 2) if res.game_fps else None,
        "load_avg_before": [round(x, 1) for x in load_before] if load_before else None,
        "cpu_sample": cpu,
    }
    dumps = sorted(p for ext in ("*.avi", "*.mkv") for p in dump.rglob(ext))
    if dumps:
        ffprobe = locate.find_ffmpeg(name="ffprobe")
        probe = subprocess.run([ffprobe, "-v", "error", "-count_packets", "-select_streams", "v:0",
                                "-show_entries", "stream=codec_name,pix_fmt,width,height,nb_read_packets",
                                "-of", "json", str(dumps[0])], capture_output=True, encoding="utf-8", errors="replace")
        try:
            report["dump"] = json.loads(probe.stdout)["streams"][0]
        except (ValueError, KeyError, IndexError):
            report["dump"] = probe.stderr.strip()[-300:]
        report["dump"]["bytes"] = dumps[0].stat().st_size
    print(json.dumps(report, indent=2))
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if res.reason == "finished" else 1


def _progress_printer(label: str):
    """Single-line progress for a render: frames done, emulation speed and ETA."""
    state = {"t0": None, "f0": None, "shown": 0.0}

    def show(current: int, target) -> None:
        now = time.monotonic()
        if state["t0"] is None:
            state["t0"], state["f0"] = now, current
        if now - state["shown"] < 1.0 and (target is None or current < target):
            return
        state["shown"] = now
        done = current - state["f0"]
        elapsed = now - state["t0"]
        fps = done / elapsed if elapsed > 0.5 else 0.0
        line = f"\r  {label}: frame {current}"
        if target is not None:
            total = target - state["f0"]
            line += f"/{target} ({100 * done / total:.0f}%)" if total > 0 else f"/{target}"
            if fps > 0:
                eta = (target - current) / fps
                line += f"  {fps:.0f} game fps ({fps / 60:.2f}x real time)  ETA {int(eta // 60)}:{int(eta % 60):02d}"
        sys.stderr.write(line + "   ")
        sys.stderr.flush()

    return show


def _recordings(dump: Path) -> List[Path]:
    return sorted(p for ext in ("*.mkv", "*.avi") for p in dump.rglob(ext))


# Game frames to record before the solver starts on a recording that is still growing: enough for
# pairing detection (validate.PAIRING_PAIRS) with margin for Dolphin's write buffering.
STREAM_LEAD_FRAMES = validate.PAIRING_PAIRS + 30


def _plain_problems(ffprobe: str, video: str, probe: validate.Probe, expected: int) -> List[str]:
    """The checks for a recording without the flicker (--keep-background): one field per game frame."""
    out = []
    if probe.codec != "ffv1":
        out.append(f"recording codec is {probe.codec}, expected lossless ffv1")
    if probe.frames < expected - 4:
        out.append(f"recording has {probe.frames} frames, expected {expected}")
    gaps = [g for g in validate.timestamp_gaps(ffprobe, video, probe.rate) if g[0] < expected]
    if gaps:
        missing = sum(n for _, n in gaps)
        out.append(f"Dolphin skipped {missing} field(s) in {len(gaps)} place(s) (first at frame {gaps[0][0]}); "
                   "the game lagged there, so the video is that many frames short")
    return out


def _render_codes(args, stage_id: int, sprite: bool = False) -> List[str]:
    """Gecko codes to enable for one render. sprite: the Shy Guys are drawn (with the --shy-guy-sprite image).
    With --keep-background the game is recorded as it looks: no flicker, and nothing of the stage is removed. The
    input timing code stays: without it the game now and then slips a field, and a recorded frame is lost."""
    enabled = [config.INPUT_TIMING_CODE] if args.keep_background else list(config.FLICKER_CODES)
    if args.characters_only:
        enabled += [c for c in config.HIDE_STAGE_CODES if not (sprite and c == config.HIDE_SHY_GUYS_CODE)]
        if args.hide_items:
            enabled.append(config.HIDE_ITEMS_CODE)
        if args.hide_effects:
            enabled.append(config.HIDE_EFFECTS_CODE)
    elif not args.keep_background:
        enabled += stages.BACKGROUND_CODES[stage_id]
    if args.static_camera:
        enabled += config.STATIC_CAMERA_CODES
    if args.widescreen:
        enabled.append(config.WIDESCREEN_CODE)
    if not _hud_drawn(args):
        enabled.append(config.HIDE_HUD_CODE)
    return enabled


def _hud_drawn(args) -> bool:
    """The HUD, and with it the name tags: drawn by default, unless the stage isn't."""
    return args.hud if args.hud is not None else not args.characters_only


# Dolphin fast-forwards to a clip's start frame without printing progress, so the time it takes has to be
# allowed for in the boot timeout. It skips about 4000 game frames per second on an M1; assume far less.
MIN_SKIP_FPS = 200.0


def nametag_arg(text: str) -> Tuple[int, bytes]:
    """--nametag P1=TEXT: the port (0 for P1) and the tag's bytes. An empty TEXT hides the tag."""
    port, sep, tag = text.partition("=")
    port = port.strip().upper()
    port = port[1:] if port.startswith("P") else port
    if not sep or port not in ("1", "2", "3", "4"):
        raise argparse.ArgumentTypeError(f"{text!r}: give a port and the text, like P1=NAME (P1 to P4)")
    try:
        return int(port) - 1, slp.encode_nametag(tag)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _nametag_edits(args, replay: slp.ReplayInfo) -> Dict[int, bytes]:
    """The name tags to rewrite in this replay: --nametag's, or every tag it shows with --no-nametags."""
    if args.no_nametags:
        return {port: b"" for port, text in enumerate(replay.nametags) if text is not None}
    return dict(args.nametag)


def _render_one(args, replay_path: Path, dolphin: Path, engine: str, iso: Path, ffmpeg: str, ffprobe: str,
                codes, sprite: Optional[shyguy.Sprite] = None) -> bool:
    replay = slp.read_replay(replay_path)
    first, last = slp.clip_range(replay, args.start_frame, args.end_frame)
    is_clip = args.start_frame is not None or args.end_frame is not None
    if args.end_frame is not None and args.end_frame > replay.last_frame:
        print(f"{replay_path.name}: note: the replay ends at frame {replay.last_frame}, "
              f"rendering up to there instead of {args.end_frame}", file=sys.stderr)
    stage = stages.stage_name(replay.stage_id)
    nametags = _nametag_edits(args, replay)
    missing_tags = [f"P{port + 1}" for port in nametags if replay.nametags[port] is None]
    if missing_tags:
        shown = [f"P{port + 1} {text!r}" for port, text in enumerate(replay.nametags) if text is not None]
        print(f"{replay_path.name}: skipped, {' and '.join(missing_tags)} {'has' if len(missing_tags) == 1 else 'have'} "
              f"no name tag to change; only a tag the replay shows can be ({', '.join(shown) or 'it shows none'})",
              file=sys.stderr)
        return False
    if nametags and not _hud_drawn(args):
        print(f"{replay_path.name}: note: name tags are drawn with the HUD, which this render hides "
              "(--hud draws both)", file=sys.stderr)
    if args.characters_only:
        if replay.stage_id not in stages.CHARACTERS_ONLY_TESTED:
            print(f"{replay_path.name}: note: {stage} hasn't been checked in characters-only mode; "
                  "items or enemies the stage spawns would still show", file=sys.stderr)
    elif not args.keep_background and not stages.is_supported(replay.stage_id):
        print(f"{replay_path.name}: skipped, {stage} has no background-removal codes "
              f"(supported: {', '.join(stages.supported_stage_names())}; "
              "--characters-only and --keep-background work on every stage)", file=sys.stderr)
        return False

    if sprite and replay.stage_id != shyguy.STAGE_ID:
        print(f"{replay_path.name}: note: {stage} has no Shy Guys, so --shy-guy-sprite does nothing here",
              file=sys.stderr)
        sprite = None

    out_dir = Path(args.out_dir).expanduser() if args.out_dir else replay_path.resolve().parent
    variant = [label for on, label in ((is_clip, f"frames {first} to {last}"),
                                       (args.characters_only, "characters only"),
                                       (args.keep_background, "with background"),
                                       (args.static_camera, "static camera"),
                                       (args.widescreen, "widescreen"),
                                       (args.animelee, "animelee"),
                                       (sprite, "shy guy sprite"),
                                       (args.raw_resolution, "raw resolution"),
                                       (nametags and args.no_nametags, "no name tags"),
                                       (nametags and not args.no_nametags, "name tags changed"),
                                       # labelled 60 fps: kept apart from a 59.94 render of the same replay
                                       (args.export_camera, "60 fps")) if on]
    name = replay_path.stem + (f" ({', '.join(variant)})" if variant else "")
    work = Path(tempfile.mkdtemp(prefix="slp2alpha-"))
    user, logs = work / "user", work / "logs"
    dump = config.dump_dir_for(engine, user, work / "dump")
    enabled = _render_codes(args, replay.stage_id, sprite is not None)
    config.write_user_dir(user, codes, enabled=enabled, scale=args.scale, engine=engine,
                          cpu_thread=args.dual_core, debug_logging=args.debug, video_backend=args.backend,
                          custom_textures=sprite.textures if sprite else None, raw_resolution=args.raw_resolution,
                          widescreen=args.widescreen)
    played = replay_path
    if nametags:
        # Dolphin plays a copy with the tags rewritten; the replay itself is left as it is.
        played = work / "replay" / replay_path.name
        played.parent.mkdir()
        slp.write_nametags(replay_path, played, nametags)
        shown = ", ".join(f"P{port + 1} {replay.nametags[port]!r} -> "
                          + (repr(slp.decode_nametag(text)) if text else "hidden")
                          for port, text in sorted(nametags.items()))
        print(f"{replay_path.name}: name tags {shown}")
    comm = work / "comm.json"
    # Dolphin records strictly between startFrame and endFrame, so these give frames first..last.
    # A startFrame above the game's first frame makes it fast-forward there (not recorded).
    # The picture of the last frame can be presented after the playback counter has moved one past it, so
    # Dolphin records one frame more than asked for: anything recorded after `last` is dropped below.
    start_frame = first - 1
    config.write_comm(comm, played, start_frame=start_frame, end_frame=last + 2)
    clip_frames = last - first + 1
    skip_frames = max(0, start_frame - slp.FIRST_FRAME)
    boot_timeout = args.boot_timeout + skip_frames / MIN_SKIP_FPS
    # Only camera exports read the camera in Dolphin, and only they relabel their videos as 60 fps.
    camera_csv = work / "camera.csv" if args.export_camera else None
    dolphin_extra = [camera.DOLPHIN_OPTION, str(camera_csv)] if camera_csv else []
    output_rate = camera.OUTPUT_RATE if camera_csv else None

    if is_clip:
        print(f"{replay_path.name}: {stage}, frames {first} to {last} ({clip_frames / 60:.1f} s) "
              f"of {replay.game_frames / 60:.1f} s -> {out_dir}")
    else:
        print(f"{replay_path.name}: {stage}, {replay.game_frames / 60:.1f} s of gameplay -> {out_dir}")
    t_start = time.monotonic()
    printer = _progress_printer("Dolphin")
    progress = {"current": None}
    dolphin_done = threading.Event()
    box = {}

    def on_progress(current, target):
        progress["current"] = current
        printer(current, target)

    def run():
        try:
            box["res"] = runner.run_dolphin(dolphin, iso, comm, user, dump, logs, stop_at_frame=last,
                                            boot_timeout=boot_timeout, on_progress=on_progress,
                                            grace_seconds=1.0, extra_args=dolphin_extra)
        finally:
            dolphin_done.set()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()

    # The flicker code draws every game frame twice. Melee keeps drawing after the last replay frame
    # (e.g. the pause screen after an LRAS quit) until Dolphin is stopped, so only this many pairs count.
    # Without the flicker (--keep-background) each game frame is one recorded field, and as many count.
    expected_pairs = clip_frames

    # The native build records Matroska, which can be read while it is written: solve alongside Dolphin.
    # A clip shorter than the lead is solved once Dolphin has finished. A recording without the flicker has
    # nothing to solve; it is encoded once Dolphin has finished.
    stream = engine == config.MAINLINE and args.stream and not args.keep_background
    outputs = None
    if stream:
        while not dolphin_done.is_set():
            current = progress["current"]
            if current is not None and current >= start_frame + STREAM_LEAD_FRAMES and _recordings(dump):
                break
            time.sleep(0.2)
        if not dolphin_done.is_set():
            time.sleep(0.5)
            video = str(_recordings(dump)[0])
            pairing = validate.detect_pairing(ffmpeg, video)
            rate = validate.probe(ffprobe, video).rate
            outputs = solve.solve(ffmpeg, video, out_dir, name, pairing.first_color, pairing.offset,
                                  fmt=args.format, pairs=expected_pairs, show_progress=False, rate=rate,
                                  source=solve.GrowingFile(Path(video), dolphin_done), output_rate=output_rate)
    worker.join()
    sys.stderr.write("\n")
    t_rendered = time.monotonic()
    res = box.get("res")
    dumps = _recordings(dump)
    if res is None or res.reason != "finished" or not dumps:
        why = "crashed" if res is None else res.reason if res.reason != "finished" else "no recording was written"
        code = None if res is None else res.returncode
        print(f"  Dolphin did not finish ({why}, exit code {code}). Logs kept in {logs}", file=sys.stderr)
        return False
    if len(dumps) > 1:
        print(f"  warning: Dolphin split the recording into {len(dumps)} files; using {dumps[0].name}",
              file=sys.stderr)
    video = str(dumps[0])

    if args.keep_background:
        probe = validate.probe(ffprobe, video)
        for problem in _plain_problems(ffprobe, video, probe, expected_pairs):
            print(f"  warning: {problem}", file=sys.stderr)
        pairs = min(expected_pairs, probe.frames)
        opaque = solve.encode_opaque(ffmpeg, video, out_dir, name, fmt=args.format, frames=pairs, rate=probe.rate,
                                     output_rate=output_rate)
        outputs = solve.SolveOutputs(opaque, None)
    else:
        report = validate.quick_check(ffmpeg, ffprobe, video, expected_pairs)
        for problem in report.problems(expected_frames=2 * expected_pairs):
            print(f"  warning: {problem}", file=sys.stderr)
        probe = report.probe
        pairs = min(expected_pairs, solve.pair_count(report.probe.frames, report.pairing.offset))
        if outputs is None:
            outputs = solve.solve(ffmpeg, video, out_dir, name, report.pairing.first_color, report.pairing.offset,
                                  fmt=args.format, pairs=pairs, show_progress=False, rate=report.probe.rate,
                                  output_rate=output_rate)
        elif (report.pairing.first_color, report.pairing.offset) != (pairing.first_color, pairing.offset):
            print(f"  warning: pairing from the first frames ({pairing.first_color}/{pairing.offset}) differs from "
                  f"the full recording's ({report.pairing.first_color}/{report.pairing.offset})", file=sys.stderr)
    camera_json = None
    if camera_csv:
        # A whole render without the flicker ends one frame short: the game's last picture comes after Slippi's
        # playback has ended, when Dolphin no longer records. Its camera row then has no video frame.
        shown_last = camera.first_shown(first) + pairs - 1
        camera_json, problems = camera.build(
            camera_csv, camera.export_path(out_dir, name), first=first, video_frames=pairs,
            replay_last=replay.last_frame, stage_id=replay.stage_id, static_camera=args.static_camera,
            replay=replay_path, stage_name=stage, width=probe.width, height=probe.height,
            scale=args.scale, fps=camera.OUTPUT_RATE, transparent=outputs.transparent, alpha_map=outputs.alpha_map,
            iso="animelee" if args.animelee else "vanilla", codes=enabled,
            last_frame=min(last, shown_last) if args.keep_background else last)
        for problem in problems:
            print(f"  warning: camera: {problem}", file=sys.stderr)
    t_done = time.monotonic()
    game_seconds = clip_frames / 60
    timing = (f"Dolphin and solver together {t_rendered - t_start:.0f} s, then checks {t_done - t_rendered:.0f} s"
              if stream else f"Dolphin {t_rendered - t_start:.0f} s, "
                             f"{'encode' if args.keep_background else 'solve'} {t_done - t_rendered:.0f} s")
    print(f"  done in {t_done - t_start:.0f} s ({timing}) for {game_seconds:.0f} s of gameplay: "
          f"{game_seconds / (t_done - t_start):.2f}x real time")
    for path in (outputs.transparent, outputs.alpha_map, camera_json):
        if path:
            print(f"  {path}")
    if args.keep:
        print(f"  work folder kept: {work}")
    else:
        shutil.rmtree(work, ignore_errors=True)
    return True


def cmd_render(args) -> int:
    """Render replays to transparent video: Dolphin records the flicker video, then the alpha solver runs."""
    if (args.start_frame is not None or args.end_frame is not None) and len(args.replays) > 1:
        print("error: --start-frame and --end-frame pick frames of one replay; "
              f"{len(args.replays)} replays were given", file=sys.stderr)
        return 2
    if args.no_nametags and args.nametag:
        print("error: --no-nametags hides every name tag; to hide only some, give them an empty --nametag (P2=)",
              file=sys.stderr)
        return 2
    ports = [port for port, _ in args.nametag]
    if len(set(ports)) != len(ports):
        print("error: --nametag was given twice for the same player", file=sys.stderr)
        return 2
    if args.keep_background:
        clash = [opt for on, opt in ((args.characters_only, "--characters-only"), (args.hide_items, "--hide-items"),
                                     (args.hide_effects, "--hide-effects")) if on]
        if clash:
            print(f"error: --keep-background draws the whole stage; it can't be combined with {', '.join(clash)}",
                  file=sys.stderr)
            return 2
    if args.shy_guy_sprite:
        problem = ("it needs --characters-only or --keep-background (Yoshi's Story's background can't be removed "
                   "with its stage showing)" if not (args.characters_only or args.keep_background) else
                   "Shy Guys are items, which --hide-items hides" if args.hide_items else None)
        if problem:
            print(f"error: --shy-guy-sprite can't be used like this: {problem}", file=sys.stderr)
            return 2
    dolphin = locate.find_dolphin(args.dolphin)
    engine = runner.engine_of(dolphin)
    if args.shy_guy_sprite and engine != config.MAINLINE:
        print("error: --shy-guy-sprite needs the headless mainline build", file=sys.stderr)
        return 2
    if args.raw_resolution and engine != config.MAINLINE:
        print("error: --raw-resolution needs the headless mainline build", file=sys.stderr)
        return 2
    if args.widescreen:
        problem = ("it needs the headless mainline build" if engine != config.MAINLINE else
                   "--raw-resolution records 640x480, which would squeeze the 16:9 picture" if args.raw_resolution
                   else "the camera export describes Melee's 73:60 picture, not the widened one"
                   if args.export_camera else None)
        if problem:
            print(f"error: --widescreen can't be used like this: {problem}", file=sys.stderr)
            return 2
    if args.export_camera:
        problem = ("it needs the headless mainline build" if engine != config.MAINLINE else
                   "GIFs are resampled to 50 fps, so their frames aren't game frames" if args.format == "gif" else
                   f"{dolphin} has no {camera.DOLPHIN_OPTION} option: {locate.build_hint()} to get one that has"
                   if camera.DOLPHIN_OPTION not in runner.dolphin_options(dolphin) else None)
        if problem:
            print(f"error: --export-camera can't be used like this: {problem}", file=sys.stderr)
            return 2
    if engine != config.MAINLINE and not args.allow_window:
        print(f"error: {dolphin} is not the headless build: it would open a window that flashes black and "
              f"white (EPILEPSY WARNING). To get the headless one, {locate.build_hint()}; "
              "or pass --allow-window to use this build anyway.", file=sys.stderr)
        return 2
    iso = locate.find_animelee_iso() if args.animelee else locate.find_iso(args.iso)
    locate.check_iso(iso)
    ffmpeg = locate.find_ffmpeg(args.ffmpeg)
    ffprobe = locate.find_ffmpeg(args.ffmpeg, name="ffprobe")
    missing = solve.missing_encoder(ffmpeg, args.format)
    if missing:
        print(f"error: --format {args.format} needs ffmpeg's {missing} encoder, which {ffmpeg} doesn't have"
              + (" (it's part of macOS)" if missing.endswith("_videotoolbox") else ""), file=sys.stderr)
        return 2
    codes = gecko.load_codes(*(locate.RESOURCES / f for f in config.CODE_FILES))
    sprite = None
    if args.shy_guy_sprite:
        sprite = shyguy.load(ffmpeg, ffprobe, Path(args.shy_guy_sprite).expanduser(), iso, args.scale,
                             args.static_camera)
        print(f"Shy Guy sprite: {args.shy_guy_sprite} as {sprite.size[0]}x{sprite.size[1]} ({sprite.variant})")
    ok = [_render_one(args, Path(r), dolphin, engine, iso, ffmpeg, ffprobe, codes, sprite) for r in args.replays]
    return 0 if all(ok) else 1


def main(argv=None) -> int:
    # Windows writes piped output in the locale's code page: a file name it can't encode must not crash a render.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    p = argparse.ArgumentParser(prog="slp2alpha", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("info", help="show replay stage, length and whether it can be rendered")
    pi.add_argument("replays", nargs="+")
    pi.set_defaults(func=cmd_info)

    pr = sub.add_parser("render", help="render replays (.slp) to transparent video")
    pr.add_argument("replays", nargs="+")
    pr.add_argument("--start-frame", type=int, metavar="FRAME",
                    help="render only from this game frame on (Slippi's frame numbers, as in `info` and "
                         "slippi-js stats: the first frame of a game is -123); one replay only")
    pr.add_argument("--end-frame", type=int, metavar="FRAME",
                    help="render only up to and including this game frame; one replay only")
    pr.add_argument("--format", default=solve.DEFAULT_FORMAT, choices=sorted(solve.FORMATS),
                    help="output format (default: mov, ProRes 4444 with alpha)")
    pr.add_argument("--out-dir", help="output folder (default: next to each replay)")
    pr.add_argument("--scale", type=int, default=1, choices=sorted(config.EFB_SCALE_FOR),
                    help="internal resolution multiplier (1 = 640x528)")
    pr.add_argument("--raw-resolution", action="store_true",
                    help="record the console's picture unstretched: 640x480 per --scale step, one row per scanline "
                         "it sends to the TV, instead of Dolphin's TV-shaped 640x528 (for CRT effects; mainline "
                         "build only)")
    pr.add_argument("--widescreen", action="store_true",
                    help="widescreen 16:9: Slippi's widescreen code widens the camera, and the recording is 856x480 "
                         "per --scale step (works with every mode; not with --raw-resolution or --export-camera; "
                         "mainline build only; docs/widescreen.md)")
    pr.add_argument("--characters-only", action="store_true",
                    help="don't draw the stage at all (works on every stage); also hides the HUD unless --hud")
    pr.add_argument("--keep-background", action="store_true",
                    help="record the game as it looks, stage background and all, without the flicker: one opaque "
                         "video (fullOpaque - NAME), no transparency and no alpha map; works on every stage")
    pr.add_argument("--hud", action=argparse.BooleanOptionalAction, default=None,
                    help="draw percents, stocks, timer and other overlays "
                         "(default: on, off with --characters-only)")
    pr.add_argument("--hide-items", action="store_true",
                    help="with --characters-only: also hide items and projectiles")
    pr.add_argument("--hide-effects", action="store_true",
                    help="with --characters-only: also hide effects (hit sparks, dust, KO blasts...)")
    pr.add_argument("--nametag", action="append", default=[], type=nametag_arg, metavar="P1=TEXT",
                    help="change what a player's name tag says (repeat for more players). Only a tag the replay "
                         "shows can be changed (`info` lists them); an empty TEXT hides it. Up to 8 letters, digits, "
                         "spaces or . , ' -; other symbols and kana take two of the 8 (docs/nametags.md)")
    pr.add_argument("--no-nametags", action="store_true",
                    help="hide every player's name tag, keeping the rest of the HUD")
    pr.add_argument("--static-camera", action="store_true",
                    help="keep the camera still: Melee's fixed camera, which shows the whole stage, without "
                         "screen shake (fighters look smaller; consider --scale 2)")
    pr.add_argument("--shy-guy-sprite", metavar="IMAGE",
                    help="Yoshi's Story, with --characters-only or --keep-background: draw the Shy Guys with this "
                         "image instead of the game's art (PNG with transparency works best). It is fitted inside "
                         "the Shy Guy's square and moves with it, mirrored when it faces left "
                         "(docs/shy-guy-sprite.md)")
    pr.add_argument("--export-camera", action="store_true",
                    help="also write 'camera - NAME.json': Melee's camera on every frame of the video (eye, look-at "
                         "point, field of view, shake), for Blender (tools/camera-export). The videos are then "
                         "labelled exactly 60 fps (docs/camera-export.md)")
    pr.add_argument("--dolphin", help="Slippi playback Dolphin: a macOS .app or the executable "
                                      "(default: the build in packages/)")
    pr.add_argument("--iso", help="Melee NTSC 1.02 ISO (default: the one set in the Slippi Launcher)")
    pr.add_argument("--animelee", action="store_true",
                    help="render with the Animelee cel-shaded skins: uses the ISO built by "
                         "tools/animelee/build_iso.py (consider --scale 2 for cleaner outlines)")
    pr.add_argument("--ffmpeg", help="ffmpeg executable (ffprobe is expected next to it)")
    pr.add_argument("--backend", help="Dolphin's video backend (default: Metal on macOS, D3D on Windows, Vulkan "
                                      "on Linux; also D3D12, Vulkan, OGL where the build has them)")
    pr.add_argument("--dual-core", action=argparse.BooleanOptionalAction, default=None,
                    help="override the playback codes' single-core setting (CPUThread)")
    pr.add_argument("--boot-timeout", type=float, default=120.0)
    pr.add_argument("--stream", action=argparse.BooleanOptionalAction, default=True,
                    help="solve while Dolphin is still recording (native build only; default on)")
    pr.add_argument("--allow-window", action="store_true",
                    help="allow a non-headless Dolphin build (its window flashes: EPILEPSY WARNING)")
    pr.add_argument("--debug", action="store_true", help="write Dolphin's log file")
    pr.add_argument("--keep", action="store_true", help="keep the work folder (raw recording, logs)")
    pr.set_defaults(func=cmd_render)

    pb = sub.add_parser("bench", help="measure Dolphin's emulation speed on this machine")
    pb.add_argument("--dolphin", required=True, help="Slippi playback Dolphin: a macOS .app or the executable")
    pb.add_argument("--replay", required=True)
    pb.add_argument("--iso")
    pb.add_argument("--record", action=argparse.BooleanOptionalAction, default=True)
    pb.add_argument("--flicker", action=argparse.BooleanOptionalAction, default=False,
                    help="enable the strobing background code (EPILEPSY WARNING if the window is visible)")
    pb.add_argument("--scale", type=int, default=1, choices=sorted(config.EFB_SCALE_FOR))
    pb.add_argument("--max-game-seconds", type=float, default=30.0)
    pb.add_argument("--time-limit", type=float, default=600.0)
    pb.add_argument("--cpu-sample-after", type=float, default=20.0)
    pb.add_argument("--boot-timeout", type=float, default=120.0)
    pb.add_argument("--fastmem", action=argparse.BooleanOptionalAction, default=None)
    pb.add_argument("--dual-core", action=argparse.BooleanOptionalAction, default=None,
                    help="override the playback codes' single-core setting (CPUThread)")
    pb.add_argument("--backend", help="video backend, e.g. Metal, D3D, D3D12, Vulkan or OGL (default: Metal on "
                                      "macOS, D3D on Windows, Vulkan on Linux for the mainline build; else the "
                                      "build's default)")
    pb.add_argument("--extra-arg", action="append", default=[], help="extra Dolphin argument")
    pb.add_argument("--code", action="append", default=[], help="extra Gecko code to enable (by name)")
    pb.add_argument("--debug", action="store_true", help="write Dolphin's log file")
    pb.add_argument("--keep", action="store_true")
    pb.set_defaults(func=cmd_bench)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except (locate.NotFound, slp.ReplayError, shyguy.SpriteError, KeyError, subprocess.CalledProcessError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
