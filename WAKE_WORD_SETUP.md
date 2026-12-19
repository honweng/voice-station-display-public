# Wake-word setup and tuning

This project uses Sherpa-ONNX keyword spotting (KWS) with the pretrained Zipformer GigaSpeech 3.3M model. The model weights are downloaded separately; the project does not train or redistribute custom model weights. Instead, it converts the chosen wake phrase into the model’s token format and configures the detector to listen for it locally.

## Reference configuration

- **Model:** Zipformer GigaSpeech 3.3M, INT8
- **Runtime:** CPU, one inference thread
- **Audio:** 16 kHz, mono, signed 16-bit PCM
- **Input chunk:** 100 ms
- **Wake gain:** the example voice service passes a 6 dB software gain to the detector
- **KWS threshold:** 0.25
- **Keyword score:** 1.0
- **Operation:** local and offline until a wake is detected

The reference installation used a USB speakerphone as its microphone, but ALSA device names and microphone characteristics vary. Select the capture device for the target system in the service environment.

## Choosing a phrase

The repository’s generic example phrase is **“Hey Assistant.”** Edit keywords_raw.txt to choose a supported phrase, then run setup-wake-words.sh to download/install the model if needed and generate the tokenized keywords.txt. Keep the generated token file local; it is produced for the installed model vocabulary.

If adding alternate spellings or pronunciations, list them in keywords_raw.txt and map them to the same wake event label, for example:

```text
HEY ASSISTANT @HEY_ASSISTANT
```

The tokenizer expands the text into the vocabulary tokens expected by Sherpa-ONNX. Exact tokens depend on the model’s vocabulary, so do not copy token sequences from another model or phrase.

## Detection flow

1. Sherpa-ONNX continuously processes microphone audio locally.
2. When it detects the configured phrase, the detector emits a listening event.
3. The bridge plays its wake cue, if configured, and starts the conversation pipeline.
4. Speech is then streamed to the configured OpenClaw Gateway Talk session.
5. After the conversation ends, the bridge returns to local wake-word detection.

Audio before wake detection is handled locally by the detector. The post-wake path is described in the project README and bridge implementation.

## Tuning

The goal is to recognize the intended pronunciation reliably without triggering on unrelated speech. The detector exposes the --keywords-threshold, --keywords-score, and --gain-db options. Lowering the threshold or raising gain can improve sensitivity, but may also increase false activations or clip loud input. Test with representative speech, noise, and distance before changing the service defaults.

The reference settings are starting points, not universal values. Keep the sample rate and PCM format aligned with the detector, and make one tuning change at a time so its effect is clear.

## Relevant files

- wake-word-detector.py — local Sherpa-ONNX detector and audio input handling
- keywords_raw.txt — editable phrase list
- keywords.txt — generated model-token configuration
- setup-wake-words.sh — dependency/model setup and keyword tokenization
- wake-bridge-native.py and native-duplex.py — wake handoff and conversation audio path
- models/README.md — model installation notes
