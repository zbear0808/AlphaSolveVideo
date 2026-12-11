# Widescreen 16:9

`--widescreen` renders Melee in 16:9: the camera sees wider (more of the stage at the sides, same height), not a stretched 4:3 picture.

```sh
cd tools/slp2alpha
python3 -m slp2alpha render replay.slp --widescreen
python3 -m slp2alpha render replay.slp --widescreen --characters-only --scale 2
python3 tools/slp2video/slp2video.py replay.slp --widescreen --bg-color 00ff00 --format mp4
python3 tools/slp2video/slp2video.py replay.slp --widescreen --model logo --crt
python3 tools/logo-stage/logo_stage.py replay.slp --widescreen
```

Leave `--widescreen` off for Melee's own 73:60 picture: every tool does both. It works with every mode and option: the stage without its background, `--characters-only`, `--keep-background`, `--static-camera`, `--hud`, name tags, `--shy-guy-sprite`, every `--format`, `--raw-resolution`, `--export-camera`, and in `slp2video` `--model` (fixed or moving camera) and `--crt`. It needs the headless mainline build.

| `--scale` | Recording |
|---|---|
| 1 | 856x480 |
| 2 | 1708x960 |
| 3 | 2560x1440 |
| 4 | 3416x1920 |

Dolphin rounds the width up to a multiple of 4, so 856 is 0.3% wider than exact 16:9 (853.3).

- **`--raw-resolution`** records the XFB as it is, 640x480 per step, widescreen or not: with `--widescreen` that holds the 16:9 picture squeezed (pixels 0.75 as wide as tall). `slp2video --crt` records that and stretches it back on the tube, to 854x480 per step (`crt_width` with the widescreen aspect): 5124x2880 out of the CRT at its default 6 px per scanline.
- **`--export-camera`** writes the aspect the game drew with: the widescreen code multiplies the camera object's aspect by 320/219 as it is set up, so Dolphin reads 1.7787519 there and the export has it as `projection.aspect`, with `render.widescreen` true ([camera-export.md](camera-export.md)). Blender's importer, `validate_camera.py` and the moving camera's model plates take the aspect from the file.
- **`--model`** (`tools/logo-stage`): the fixed camera's plate is drawn with the widescreen aspect at the widescreen size (`plate.py --widescreen`, `projection.camera_aspect`), and cached apart from the 73:60 one; the moving camera's follows its camera export.

## How it works

Two things together:

1. **The Gecko code**, `$Widescreen 16:9 (no NLR)` in [`Resources/Widescreen Codes.txt`](../Resources/Widescreen%20Codes.txt). It is Slippi's own `$Optional: Widescreen 16:9` (Dan Salvato, mirrorbender, Achilles1515, UnclePunch) from the playback build's `Sys/GameSettings/GALE01r2.ini`, which multiplies every camera's aspect by 320/219, from Melee's 73:60 to exactly 16:9, and fixes the screen flash, the offscreen bubbles and the name tags for the wider picture. Display only: frame counts and pairing are the same as without it.
2. **Dolphin's aspect**: `GFX.ini` `AspectRatio = 6` (custom stretch) with `CustomAspectRatioWidth = 16`, `CustomAspectRatioHeight = 9`, recorded aspect-corrected (`FrameDumpsResolutionType = 1`).

### Why not Slippi's code and "Force 16:9" as they are

- Slippi's widescreen code ends with the two lines of the netplay **Normal Lag Reduction** code (`043761EC 4800001C`, `04376238 48000018`). With them, playback runs to the end but Dolphin's frame dump records nothing; with `ImmediateXFBEnable = True` it records about a third of the frames. The copy in `Resources/` leaves them out.
- Dolphin's **Force 16:9** (`AspectRatio = 1`) widens the VI's 73:60 by 4/3, to 780x480: about 9% narrower than the 16:9 the code draws for (the HUD and the fighters come out squeezed). Auto (0) doesn't notice the code and stays 640x528.
- Enabling Slippi's code by name would also need the name without its `[authors]`: Dolphin matches `[Gecko_Enabled]` lines against the name cut at the `[`.

### Checked

The aspect Melee draws with is 1.2173333 x 320 / 219 = 1.7787519 in float32 (`3fe3ae24`), read back from the camera object on every frame of a widescreen camera export; `projection.WIDESCREEN_ASPECT` and `camera.drawn_aspect` compute the same bits.

On a Battlefield replay (macOS, Metal), frames 300 to 500: default, `--characters-only`, `--keep-background`, `--static-camera --characters-only` and `--characters-only --scale 2` all record 201 frames at the sizes above, with no warnings. The flicker background covers the whole width (the outer columns are pure black and pure white on alternate fields) and the transparent outputs have no opaque bars at the sides. Battlefield's main stage fits in the frame from edge to edge, which the 4:3 picture cuts off; a fighter's width and height are the same as in the 4:3 render. The HUD keeps its 4:3 layout, centred.

With the camera export, frames 300 to 500: `validate_camera.py check` and `blender` pass (Blender within 0.00023 px of `projection.LookAtCamera` on 165 probes), and `overlay` puts the stage's floors and ledges and the fighters' positions where the widescreen video shows them. `slp2video --model logo` lines the logo up with the stage's ledges and top in a `--keep-background` widescreen render of the same frames, through the fixed camera (frames 300 to 400) and the moving one (300 to 360); `--keep-background --crt` made 5124x2880 from the 854x480 picture. The same commands without `--widescreen` still give 640x528 and 3504x2880.

The widescreen code's addresses overlap none of the other codes in `Resources/` (`tools/slp2alpha/test_widescreen.py` checks that).
