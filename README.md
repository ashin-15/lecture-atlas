<img src="lecture_atlas/web/lecture-atlas.svg" alt="Lecture Atlas logo" width="96">

# Lecture Atlas

**Read, search and replay your lectures on Linux.**

Lecture Atlas turns English lecture recordings into text on your own computer and keeps them in class order. Search for a word, select the passage, and hear that moment again. Audio is never uploaded.

![A sample lecture open in Lecture Atlas, with its courses, transcript, timeline and player](docs/images/reader.png)

## What it does

- **Replay from the words.** Select a passage and the recording moves there. Listen at 1× to 2× speed.
- **Search every lecture.** Find words in any order, or put them in quotation marks to match exactly.
- **Import what you have.** WAV, MP3 and M4A recordings, SRT and WebVTT captions, or plain text notes.
- **Start from a YouTube link.** Get a video's captions with your own copy of yt-dlp, or paste its transcript. [More](docs/USER-GUIDE.md#youtube-links).
- **Keep courses in order.** Each course has its own heading, with lectures listed by class date.
- **Write study notes, if you want them.** Claude or ChatGPT can write notes, formulas and a concept map from the transcript, plus the lecture's note photos with Claude Code or Codex. **Show sources** lists the exact quotes, times and photos behind each block.

![Study notes and a concept map for a bundled sample lecture](docs/images/study-notes.png)

*Study notes written by Claude for a bundled sample lecture.*

## Install

You need a 64-bit Intel or AMD computer with CachyOS or Ubuntu 24.04, and `curl`. A script, `install.py`, does the installation. The command below downloads it with `curl` and then runs it with Python. Copy the line into a terminal; no GitHub account is needed:

```sh
curl -qfsSm 120 --create-dirs -o ~/.cache/lecture-atlas-install.py https://raw.githubusercontent.com/ashin-15/lecture-atlas/7490427c8475bde0dc5a41514fc9dce95145d1ca/install.py && /usr/bin/python3 -I ~/.cache/lecture-atlas-install.py
```

The script asks before adding any missing system package, and puts Lecture Atlas in your applications menu. Run the same command again to update. [Installing](docs/INSTALLING.md) covers rolling back, uninstalling and what is checked.

## First steps

1. Open **Lecture Atlas** from your applications menu. Two short sample lectures are ready to try.
2. Choose **Import** to add a lecture. For your first recording, the app offers a one-time download of about 260 to 310 MB for transcription. Recordings also need FFmpeg from your package manager.
3. For study notes, choose **No account** at the top, connect a plan, then open a lecture and choose **Create study notes**.

## What leaves your computer

Your recordings never do. A [YouTube link](docs/USER-GUIDE.md#youtube-links) contacts YouTube when you look it up or download from it. Transcript text leaves only when you ask for notes or a map and press the button in the dialog, where you can read the exact text first. With Claude Code or Codex, every note photo in the lecture goes with study notes; remove a photo from the lecture to keep it on your computer. It goes to the one service you selected:

| You use | Text goes to | Cost |
| --- | --- | --- |
| Claude Code, signed in to a Claude plan | Anthropic | Your plan's usage limits |
| Codex, signed in to ChatGPT | OpenAI | Your plan's allowance |

These programs add text of their own: Claude Code adds details such as your operating system, and Codex adds your global `AGENTS.md` instructions if you have that file. The [user guide](docs/USER-GUIDE.md) says more, including how long text is kept. The app also offers a direct ChatGPT sign-in and an Anthropic API key, but neither has been confirmed working with the live service yet.

Your library stays in `~/.local/share/lecture-atlas` and is not encrypted.

**Check important wording.** Transcription and AI notes can be wrong. Notes mark what the lecture said, what the AI added and what is uncertain, but the app cannot check that added knowledge is correct.

## Help and development

- [User guide](docs/USER-GUIDE.md): every feature, study notes, transcription and stored data
- [Changelog](CHANGELOG.md)
- Found a bug or have an idea? [Open an issue](https://github.com/ashin-15/lecture-atlas/issues).
- To run from a copy of the source, install the [requirements](docs/USER-GUIDE.md#run-from-source), then run `python3 -m lecture_atlas`.
- `tools/check.sh` runs every check. [Releasing](docs/RELEASING.md) explains how versions are published.

## Licence

[GPL-3.0-only](LICENSE). Formulas are drawn by a bundled copy of [KaTeX](https://katex.org), under its own [MIT licence](lecture_atlas/web/katex/LICENSE).
