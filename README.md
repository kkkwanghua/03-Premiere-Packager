# Premiere Project Packager

Premiere Project Packager is a desktop utility for collecting the media used by a selected Adobe Premiere Pro sequence and copying the selected files into a package folder.

## Features

- Open a `.prproj` file and list sequences automatically.
- Generate a media manifest for one sequence.
- Include nested sequence media by default.
- Filter media by custom path keywords.
- Show media counts, package size, offline media count, and copy progress.
- Copy selected online media to a target folder.

## Run

```bash
python3 main.py
```

The drag-and-drop UI uses `tkinterdnd2`. A local copy is bundled in this repository so the app can run without depending on another local project path.

## Version

Current version: `1.1.1`
