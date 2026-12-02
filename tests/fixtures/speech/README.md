# Auto Sync speech fixture

`dialogue.opus` is a 3-minute **synthetic** dialogue used by the Auto Sync
tests (`tests/test_autosync_engine.py`, `tests/test_autosync_api.py`, the
Playwright scenarios and the screenshots). `dialogue.json` holds the exact
start and end of every utterance in it (37 entries, 75.9 s of speech, low
background noise), so the tests know the true timing of every subtitle.

No real media, voices or subtitles are included:

* the lines were written for this project;
* speech was synthesized with [Flite](http://cmuflite.org) 2.2 using the CMU
  voices `slt`, `rms`, `awb` and `kal` (Flite and its voices are distributed
  under a permissive BSD-style license by Carnegie Mellon University);
* the timeline was assembled with `tools/build_dialogue.py`
  (`clips 180 normal 7`) from the clips made by `tools/gen_clips.py`, then
  encoded with `ffmpeg -c:a libopus -b:a 16k -application voip`.

The tests mux this audio into tiny videos at test time (`tests/sync_fixtures.py`,
FLAC audio, 64×36 gray picture) and derive every subtitle variant
arithmetically: a subtitle with drift `scale` and offset `offset` has each
time `(T − offset) / scale`, so the correction to find is exactly known.

Regenerating requires `flite`, `ffmpeg` and numpy; it is not needed to run
the tests.
