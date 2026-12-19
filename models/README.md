# Wake-word model installation

The Sherpa-ONNX model is not redistributed in this repository. Obtain a compatible
keyword-spotting model from the upstream Sherpa-ONNX project, review its license
and terms, then install/extract it under `models/` using the model directory
expected by `wake-word-detector.py`. Do not commit model archives or weights.

The bridge requires Python 3, Sherpa-ONNX runtime/model assets, ALSA utilities
and capture/playback devices. Install Python packages in a local virtual
environment from the deployment's pinned requirements; do not copy a venv.
See `README.md` for installation and `WAKE_WORD_SETUP.md` for wake-phrase configuration and verification.
