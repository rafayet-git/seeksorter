## Draft

To prepare: check sortseeker logs and make temp folder

### Slide 0 — Title

Seeksorter

Rafayet Hossain, 12/7/2026

### Slide 1 — Problem

Downloading an album from Soulseek took four steps after the files arrived:

- Open the folder in MusicBrainz Picard and fix the tags.
- Check that Picard did not attach the songs to the wrong release.
- Move the folder into the music library by hand.
- Repeat that for every album.

I had to do this because some albums I downloaded were not tagged properly, which became an issue for the music players I used. Some albums might show up with different artists, some might not have a proper cover art, etc.

The library was one flat directory. Finding an album meant remembering the folder name, which was not standardized.

### Slide 3 — What it does

- Groups albums in a library folder, sorted by album artist -> {albums, ep, single, etc.} -> (year) album
- Matches each album on MusicBrainz and rewrites the tags from that release. (That is how it gets info on where to sort it)
- Fills in missing cover art, using existing cover art images, or using Cover Art Archive -> Deezer -> iTunes
- Sends an uncertain album to `_review` (we would need to manually tag and sort this) 
- Moving files can be undone
- Watches slskd and sorts a download after a folder finished downloading.

### Slide 3 — Demo

Demo

Copy `~/Music` to `temp/Music` and make `temp/library`. The copy is a snippet of the server library. 

Show the folder before sorting:
```sh
tree -d temp/Music
```

Scan, sort, then show the library:

```sh
uv run seeksorter scan temp/Music 
# It is fast now, because the MusicBrainz lookups were already cached on data/musicbrainz.db, on a sqlite database. Usually it takes 1-2 seconds per album.

# Show the scanned and review folders on top
uv run seeksorter run temp/Music --library temp/library
tree -d temp/library

# After showing, show the undoing. We store all moves on a journal.db so that we can easily undo what Seeksorter did. This doesn't undo tags.
uv run seeksorter undo 
```

I can't show a download in process but I can show how it works

Open slskd, show events tab, show DownloadFileComplete

When it is triggered, it gets read by seeksorter. Show logs:

```sh
cd ~/slskd 
docker compose logs -f seeksorter  # Show scanning and downloads being processed
ls ~/Music/download # should be empty
ls ~/Music/library
ls ~/Music/_review
```

### Slide 4 — Future improvements

- Improve the pass rate for uncertain albums (less albums on _review)
- Test more albums, downloads, edge cases (I didn't test much with more album types.)
- A way to see and undo applied tags, since they aren't undone currently
- Add support for it to work on partial album downloads (Currently if we download a track later, it will fail because the album is already on our library.)

### Slide 5 — Close

Questions?

https://github.com/rafayet-git/seeksorter

