# Third-Party Notices & Attribution Ledger

This master repository incorporates architectural patterns, algorithmic logic, and structural designs adapted from the following open-source projects. All original copyrights and license permissions are gratefully acknowledged.

---

### 1. AI YouTube Shorts Generator
- **Project URL:** https://github.com/Anil-matcha/AI-Youtube-Shorts-Generator
- **Copyright:** (c) 2026 Anil Chandra Naidu Matcha
- **License:** MIT License
- **Adopted Patterns:** Transcript chunking with configurable overlap; segment boundary adjustment heuristics; deduplication and suppression of overlapping candidate intervals.

```text
MIT License

Copyright (c) 2026 Anil Chandra Naidu Matcha

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
```

---

### 2. ClipMint
- **Project URL:** https://github.com/kleZ799/clipmint
- **Copyright:** (c) 2024 Anil Chandra Naidu Matcha, (c) 2026 Parth Bhadana
- **License:** MIT License
- **Adopted Patterns:** Independent hook scoring model; multi-signal explainable scorecard; feedback collection hooks for published performance.

```text
MIT License

Copyright (c) 2024 Anil Chandra Naidu Matcha
Copyright (c) 2026 Parth Bhadana

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
```

---

### 3. ClippyMe
- **Project URL:** https://github.com/fralapo/clippyme
- **Copyright:** (c) 2026 ClippyMe
- **License:** MIT License
- **Adopted Patterns:** Durable checkpoint journal state machine; crash recovery; post-render quality assurance checks (stream inspection, duration tolerance, black-frame warnings).

```text
MIT License

Copyright (c) 2026 ClippyMe

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
```

---

### 4. YouTube Tracker
- **Project URL:** https://github.com/thevops/youtube-tracker
- **Copyright:** (c) thevops
- **License:** MIT License
- **Adopted Patterns:** Channel RSS feed polling; deduplication hash registry; lightweight watcher loops.

---

### 5. OpenShorts
- **Project URL:** https://github.com/mutonby/openshorts
- **Copyright:** (c) 2024 OpenShorts
- **License:** MIT License
- **Adopted Patterns:** Multi-speaker split framing layout heuristics and transcript segment mapping.

---

### 6. Auto-Clipping
- **Project URL:** https://github.com/rawiansyahas/auto-clipping
- **Copyright:** (c) 2026 Rawi
- **License:** Apache License 2.0
- **Adopted Patterns:** Batch segmentation workflow concepts and faster-whisper alignment conventions.

---

### 7. Stable-TS
- **Project URL:** https://github.com/jianfch/stable-ts
- **Copyright:** (c) Jian
- **License:** MIT License
- **Adopted Patterns:** Word-level subtitle positioning, line wrapping, and ASS caption styling rules.

---

### 8. ffmpeg-python
- **Project URL:** https://github.com/kkroening/ffmpeg-python
- **Copyright:** (c) Karl Kroening
- **License:** Apache License 2.0
- **Adopted Patterns:** Functional filtergraph composition idioms for video cropping and scaling.

---

### 9. SupoClip
- **Project URL:** Internal upstream reference (`supoclip_repo`)
- **Copyright:** (c) SupoClip Contributors
- **License:** GNU Affero General Public License v3.0 (AGPL-3.0)
- **Adopted Patterns:** YuNet OpenCV DNN face detection, smart 9:16 reframe crop window trajectory calculations, dynamic karaoke ASS subtitle generation with 6% safe margins, interview split-screen filtergraphs, and Meta/YouTube social uploader chunking patterns.

---

### 10. YuNet face detection model (OpenCV Zoo)
- **Project URL:** https://github.com/opencv/opencv_zoo/tree/main/models/face_detection_yunet
- **License:** MIT License (full text: `packages/ytc_backends/src/ytc_backends/vision/models/LICENSE-yunet`)
- **Shipped File:** `face_detection_yunet_2023mar.onnx`, unmodified, inside the `ytc_backends` wheel.

---

### 11. Caption fonts
- **Shipped Files:** the 21 `.ttf` files in `data/fonts/` (Anton, Archivo Black, Bangers, Barlow Condensed, Bebas Neue, DM Sans, Inter, League Spartan, Montserrat, Nunito Sans, Open Sans, Oswald, Poppins, Raleway, Roboto, Rubik, Sora, TikTok Sans, Urbanist, Work Sans), unmodified.
- **License:** SIL Open Font License 1.1 (full text: `data/fonts/OFL.txt`). Each font's copyright line is in `data/fonts/FONTS.md` and in the font file.
- **Use:** burned into rendered captions by libass. The fonts may be bundled with this software but not sold on their own.
