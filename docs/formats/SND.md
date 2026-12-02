# SND / WAV / WHD — Mini Ninjas Sound System

Mini Ninjas uses three file types for audio, all living beside the scene zip files.

## File types at a glance

| Extension | Role | Location |
|-----------|------|----------|
| `.WHD`    | Sound index (name, offset, format, sample count per sound) | `Scenes/**/*.WHD` (beside each .zip) |
| `.WAV`    | Raw audio data — always 16-bit signed mono PCM, regardless of original format | `Scenes/**/*.WAV` |
| `.SND`    | Scene sound manifest — maps sound paths to streaming `.str` files (language-specific) | Inside scene .zip |
| `.str`    | Streaming audio (music / voice). Magic: `IOISNDSTREAM` | Game root (`PC_Eng.str`, `PC_Def.str`, …) |

## WHD/WAV file pair — detailed format

Each level has a loose WHD+WAV pair next to its zip.  The WHD is the index, the WAV holds all the raw samples for that level.

### WHD file header (16 bytes)

| Offset | Type | Value |
|--------|------|-------|
| 0x00 | uint32 | Offset of the entry table end (= file_size − 16) |
| 0x04 | uint32 | File size |
| 0x08 | uint32 | Version major = 3 |
| 0x0C | uint32 | Version minor = 4 |

Entries follow immediately at offset 0x10 and continue until `table_end`.

### WHD entry layout (variable size)

Each entry =  **name field** + **64-byte data block**.

**Name field**: null-terminated ASCII path string (e.g. `SFX/Movement/Whoosh/Whoosh_001.wav`), padded with null bytes to the next multiple of 16.

**64-byte data block** (relative to block start):

| Offset | Type   | Field |
|--------|--------|-------|
| 0x00   | uint32 | Reserved (always 0) |
| 0x04   | uint32 | This entry's byte offset in the WHD file (sanity check field) |
| 0x08   | uint32 | Source codec: **1** = PCM, **17** = IMA ADPCM (see note below) |
| 0x0C   | uint32 | Sample rate (Hz). Exact for PCM sources; may vary slightly for ADPCM-origin sounds |
| 0x10   | uint32 | Original bits per sample: 16 (PCM) or 4 (ADPCM) |
| 0x14   | uint32 | Data size in bytes (= num_samples × 2; pre-computed for direct use) |
| 0x18   | uint32 | **WAV data offset** — byte offset in the .WAV file where this sound's PCM starts |
| 0x1C   | uint32 | Unknown (2 for PCM-origin sounds, 1 for ADPCM-origin) |
| 0x20   | uint32 | Unknown |
| 0x24   | uint32 | **Number of samples** |
| 0x28   | uint32 | Loop-start sample index |
| 0x2C   | uint32 | Loop-end sample index (0xCDCDCDCD = not looping) |
| 0x30   | uint32 | Zero |
| 0x34   | uint32 | 0xCDCDCDCD (uninitialized / padding) |
| 0x38   | uint32 | 0xCDCDCDCD (uninitialized / padding) |
| 0x3C   | uint32 | Zero |

> **Codec note**: Regardless of the `codec` field value, the audio in the .WAV file is **always pre-decoded 16-bit signed mono PCM**.  The codec field records what format the original source asset was in, not the storage format.  This means you can treat every sound as raw s16le PCM.

### WAV file layout

The .WAV file is NOT a standard RIFF WAV.  It starts with a 16-byte header that mirrors the WHD file header:

```
uint32  0                 (unknown / always 0)
uint32  total_audio_size  (approximate; slightly different from file size)
uint32  3                 (version major)
uint32  4                 (version minor)
```

After the header, audio blocks are stored in no particular order.  Each WHD entry's `WAV data offset` gives the exact byte position.

### Extracting sounds

Use `Tools/extract_sounds.py`:

```
# List all sounds in a single level
python Tools/extract_sounds.py "mini ninjas copy/Scenes/frontend.WHD" --list

# Extract sounds from one level
python Tools/extract_sounds.py "mini ninjas copy/Scenes/Locations/C01/C01_NinjaVillage_Main.WHD"

# Extract ALL levels at once
python Tools/extract_sounds.py
```

Output: `Tools/out/sounds/<level-name>/<category>/<sound-name>.wav` — standard RIFF PCM WAV, playable in any media player.

### Data size computation

```
data_size_bytes = num_samples × 2   (16-bit = 2 bytes, mono = 1 channel)
```

Music tracks (codec = 0x800001) reference streaming data from `.str` files that is larger than the .WAV file.  These produce truncated/empty output from the extractor.

---

## SND file (inside zip) — scene sound manifest

The `.SND` file inside each level zip is a separate index pointing to language-specific streaming audio files (`.str`).

### SND header (16 bytes)

Same layout as WHD:
| Offset | Field |
|--------|-------|
| 0x00 | table_end offset |
| 0x04 | file size |
| 0x08 | version major (3) |
| 0x0C | version minor (4) |

After the header, the SND lists the `.str` filenames it references (e.g. `PC_Def.str`, `PC_Eng.str`, `PC_Ger.str`, …) then contains entries mapping sound events to positions within those streaming files.

The SND format has not been fully decoded — the streaming music/voice system was not needed for the invisible-sword mod work.

---

## .str streaming files — IOISNDSTREAM

Files: `PC_Def.str`, `PC_Eng.str`, `PC_Ger.str`, `PC_Fre.str`, `PC_Spa.str`, `PC_Ita.str`, `PC_Dut.str`, `PC_Rus.str`, `PC_Pol.str` in the game root.

Magic bytes: `49 4F 49 53 4E 44 53 54 52 45 41 4D` = `IOISNDSTREAM`

In this Steam build, all `.str` files are 56-byte stubs (header only, no audio data).  Music and dialogue are stored in the WHD/WAV system, not as streaming audio.

---

## Sound category breakdown (C01 Ninja Village)

The WHD for C01 contains ~2500 sounds organized into:
- `SFX/Characters/Voice/Hiro/…` — Hiro's grunts, expressions, attack cries
- `SFX/Characters/Voice/<enemy>/…` — enemy audio
- `SFX/Weapons/…` — sword swings, impacts, bow shots
- `SFX/Movement/…` — footsteps, whooshes, cloth
- `SFX/Environment/…` — ambient environment sounds
- `Music/…` — background music cues
- `Dialog/…` — voiced dialogue
