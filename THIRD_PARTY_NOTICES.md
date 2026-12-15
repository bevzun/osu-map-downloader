# Third-Party Notices & Attributions

**osu! Map Downloader** itself remains licensed under its repository [`LICENSE`](LICENSE) (*All Rights Reserved*).
The Beatmap Analysis Engine v2 (**BAE v2**) design draws architectural concepts and structural feature ideas from the open-source projects audited below. No source files from external repositories were copied verbatim; BAE v2 is implemented cleanly in Python 3.12 stdlib + `rosu-pp-py`.

---

## Evaluated & Referenced Open-Source Projects

### 1. Ayreth/OsuMapMatcher — MIT License
- Repository: https://github.com/Ayreth/OsuMapMatcher
- Concepts referenced: fixed name-indexed `FEATURE_SPEC` vectors, mod-aware feature extraction, bounded robust scaling (`±5`), group-weighted normalized similarity & human-readable distance explanations.

```text
MIT License

Copyright (c) 2026 Ayreth

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### 2. Raregendary/SimpleBeatmapAnalyzer — MIT License
- Repository: https://github.com/Raregendary/SimpleBeatmapAnalyzer
- Concepts referenced: objective 1/4-beat run classification (`doubles`, `triples`, `bursts`, `streams`, `deathstreams`), longest stream tracking, edge-to-edge normalized spacing, and stream/jump gap classification.

```text
MIT License

Copyright (c) 2023 Raregendary

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### 3. AliKhairy/osu-beatmap-classifier — MIT License
- Repository: https://github.com/AliKhairy/osu-beatmap-classifier
- Evaluated for: optional multilabel beatmap classifier / ONNX inference boundary. Heavy runtime dependencies (`tensorflow`, `scikit-learn`, `tf2onnx`, `onnx`) were **not** bundled; instead `app/core/beatmap_features.py` exposes an optional zero-dependency classifier hook.

```text
MIT License

Copyright (c) 2025 Ali Khairy

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## Research-Only References (No Code Reused)

- **HaikonCF/BeatInsight** (`https://github.com/HaikonCF/BeatInsight`): GitHub license metadata reports `NOASSERTION` (unclear redistribution terms). Inspected at conceptual research level only; zero code reused.
- **OliBomby/Mapperatorinator** (`https://github.com/OliBomby/Mapperatorinator`, MIT): Deep-learning spectrogram generation framework (PyTorch); out of scope for lightweight desktop inference, research-only, zero code reused.
