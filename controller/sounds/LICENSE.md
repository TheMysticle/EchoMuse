# Bundled sounds

`response_timeout.pcm` is an offline synthesized message: “Sorry, the response
timed out.” Generated once with [Piper](https://github.com/OHF-Voice/piper1-gpl)
and the `en_GB-alba-medium` voice (default settings), resampled with soxr to
mono signed 16-bit little-endian PCM at 48 kHz and lowered 4 dB (peak −4 dBFS,
mean −19.5 dB). It replaced an eSpeak NG clip on 2026-11-19, which users heard
as robotic. No speech service or model is needed to play this recovery message.

`response_done.pcm` (“Done.”) was made the same way, same voice and level. It
plays instead when the model went quiet after a tool that changes something
had already succeeded (`response_timeout_acted`).

The Alba voice is trained on the Alba speech corpus (University of Edinburgh,
<https://datashare.ed.ac.uk/handle/10283/3270>) and fine-tuned from the
Hi-Fi TTS reader 92 model; both are licensed under
[Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/).
The recording is synthesized speech in that voice, not part of either corpus.

`timer_finished.flac` is taken unmodified from the Home Assistant Voice
Preview Edition sound set, so a finished timer sounds like the one people
already know from HA's own hardware rather than a tone this project invented.

[Home Assistant Voice Preview Edition Sounds](https://github.com/esphome/home-assistant-voice-pe/tree/dev/sounds)
© 2024 by [Clayton Charles Tapp](https://www.cctaudio.com/) is licensed under
[Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/).

CC BY 4.0 permits redistribution, including in this project, provided the
attribution above travels with it — which is why this file sits beside the
audio rather than only in a commit message.

There is no fallback sound: if the audio is missing or cannot be decoded the
controller logs an error and refuses to ring, so this file is load-bearing and
must ship wherever the controller runs (see `COPY sounds/` in the Dockerfile).
