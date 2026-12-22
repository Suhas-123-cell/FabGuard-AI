# Monitor your own machine

Running `fabguard-monitor` on a live stream or a recording. Moved out of the [README](../README.md),
which keeps a summary. How the monitor submits alarms, and what happens when the API is down or the
monitor is stopped, is in [RUNTIME.md](RUNTIME.md#the-monitors-submissions).

No industrial hardware is needed to try this. `fabguard-monitor` reads a WAV file or raw 16-bit
mono PCM on stdin, resamples to 42 kHz, and takes the first two minutes as the machine's healthy
baseline. After that it prints one JSON line per half second, and an `alarm` line with an evidence
artifact when 3 of 5 windows are abnormal. A desk fan and a laptop microphone are enough:

```bash
# macOS microphone (Linux: arecord -q -f S16_LE -r 48000 -c 1 -t raw)
ffmpeg -loglevel error -f avfoundation -i ":0" -ac 1 -ar 48000 -f s16le - \
  | uv run fabguard-monitor - --rate 48000 --machine desk-fan

uv run fabguard-monitor recording.wav --channel 0      # a recorded file instead
```

The baseline needs at least 120 windows, which is 60.5 seconds; a shorter `--baseline-seconds` is
refused with exit code 2. Stop the monitor with Ctrl-C or SIGTERM (a service stop, `docker stop`):
either way it warns about each alarm not yet submitted and names its artifact.

Let the fan run normally until the `commissioned` line, then change it: a fold of paper taped to
the guard so the blades flick it, or a different speed. Keep fingers clear of the blades.

This shows the software path, not detection quality. The baseline is assumed healthy and is never
checked; two minutes is far shorter than the 72 hours that worked on IMS, so expect false alarms as
room noise or temperature drifts; and a microphone hears the room as well as the machine. Alarms
can be submitted for an investigation with `--modality vibration --submit`, because investigations
read vibration evidence: feed it a vibration sensor (an accelerometer through an audio interface,
or a contact microphone), not a room microphone. Submission runs in the background so an API
outage does not pause the stream: the alarm line says `"submission": "queued"` and the outcome
follows as its own `submission` line.
