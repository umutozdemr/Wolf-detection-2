# Audio Clips

Add `.wav` recordings of normal human conversation (around 10 seconds each) to
this folder. Use recorded human voices. For each new clip, keep its source URL,
creator, license, and any edits in this README.

## Recording sources

- [Indoor adult murmur, couple.wav](https://freesound.org/people/SpliceSound/sounds/260124/?downloaders=1)
  by SpliceSound, CC0. An indoor recording of two adults talking.
- [Busy university square, two students talk](https://freesound.org/people/SoundEnsemble/sounds/272186/)
  by SoundEnsemble, CC0. An outdoor conversation recording with ambient sound.
- [Mozilla Common Voice datasets](https://common-voice.github.io/common-voice-docs/en/datasets/).
  Community speech recordings under CC0. Convert selected MP3 clips to PCM WAV
  before adding them to this folder.

`main.py` picks a random `.wav` file from here whenever a wolf is confirmed and avoids repeating the same clip twice in a row. Based on Zanette et al. (2023), calm human speech works better than dog barking or gunshots, with outdoor playback around 60 dB at 10 m.
