# Telegram to YouTube: implementation plan

## What the client needs

One command, `python tg_to_youtube.py`, that keeps running and:

1. notices every new video in a Telegram group, including videos sent as documents
2. downloads and queues it
3. publishes from the queue at 7 fixed times a day (IST), never more than 7 a day
4. never uploads the same Telegram message twice, even after a crash or restart
5. writes a sensible title, description and hashtags without anyone present

Requirement 4 matters most: a duplicate on a public channel can't be quietly undone.

## Gaps in the old script

| Client requirement | Old script | New script |
| --- | --- | --- |
| Runs continuously | Ran once and exited | Three loops: monitor, download, upload |
| Videos sent as documents | Missed if Telegram had not tagged them as video | Detected by file type and extension |
| 7 slots a day, IST | None | 00:00, 06:00, 09:00, 12:00, 15:00, 18:00, 21:00 |
| Persistent queue | None | `pending_videos.json` |
| Messages sent while the laptop was off | Only the last 100 posts | Everything since the last message seen |
| Shorts or regular | `#shorts` on everything | ffprobe duration and orientation |
| No caption | Stopped and waited for typing | Automatic fallbacks, never waits |
| Failed upload | Crashed | Retries, resumes, or sets the video aside |

## Design decisions

**Schedule**
- The 12:00 AM slot counts as the first upload of the new day, because the counter resets at midnight IST.
- A slot stays open for 60 minutes. If the laptop wakes at 9:20, the 9:00 upload still happens. After that the slot is lost and the video waits for the next one, so uploads never bunch up.
- An empty queue skips the slot, as specified.

**No duplicates**
- A video is recorded in `uploaded.json` the moment YouTube confirms it. The file is deleted only after that.
- The upload session is saved while uploading. After a crash the script asks YouTube how that session ended before sending anything.
- The same video forwarded twice in the group is uploaded once.
- A second copy of the script refuses to start.
- A damaged history file stops the script. It is never treated as empty.

**Which videos are published**
- Under 20 seconds: never. They are not even downloaded when Telegram tells the length.
- With another channel's name (logo, watermark, ticker, @handle, credit, spoken, or on a reporter's microphone): never.
  Google AI looks at ten pictures, the sound and the caption. The video goes to "Set aside" with the name found, and
  "Publish anyway" overrides it. `SKIP_MICROPHONE_LOGOS = False` allows names that are only on microphones.
- A video that could not be checked is not uploaded. A logo visible only briefly between the ten pictures can be missed.

**Shorts and long videos**
- 20 seconds to about 2 minutes (130 seconds): Short. YouTube accepts only vertical or square videos as Shorts, so
  horizontal ones are converted to 1080x1920 with a blurred background.
- Longer: long video. A vertical one of up to 3 minutes would still become a Short on YouTube, so it is converted to
  1920x1080.

**Thumbnails**
- Google AI picks the best picture and 2 to 5 words. FFmpeg draws them. A title typed on the dashboard replaces the words.
- The channel must be phone-verified for custom thumbnails. YouTube may show its own frame for Shorts.

**Title, description, hashtags**
- Title: first caption line. Description: full caption plus hashtags. Telegram links, @names and "join our channel" lines are removed; credit names are kept.
- No caption: Google AI title, then file name, then the title stored in the file, then the channel topic and the video's date.
- Hashtags: the caption's own, then those Google AI wrote for that video. Without AI: Jan Suraaj and Bihar topic tags matched by keyword, title words, then the channel's own. At most 15.
- Mentions: only handles listed in the settings. Tagging unrelated big channels for reach risks a spam strike.
- Editing the Telegram caption before a video's slot changes its YouTube title. Deleting the post cancels the upload.

- Videos with a real title go first. Untitled ones follow when no titled video is ready. Small files are downloaded first until three are ready, so a slow download does not leave a slot without a good video.

**Google AI (Gemini)**
- Leaders in the `PEOPLE` list are named only if the video's speech, on-screen text or caption names them. Otherwise that hashtag or sentence is dropped, and a wrong title rejects the whole text.
- Runs when `.env` contains a Gemini key. It gets the sound and ten pictures of each downloaded video, checks it for other channels, and writes a title, description, hashtags and thumbnail words. A real caption stays the title.
- If Google is busy or over its limit, the app asks again later. Unchecked videos wait, so a long outage can cost a slot.
- Answers in which the AI repeats itself are thrown away.
- The sound and pictures are sent to Google. Under Google's free plan they may be used to improve its products, so check the current terms.
- It cannot see live YouTube trends. This key has no access to Google Search or to YouTube data.

**Dashboard**
- Opens in the browser at `http://127.0.0.1:8765` when the script starts. Only this computer can reach it, and the page cannot load anything from the internet.
- Shows today's 7 slots, the queue with planned times, captions and YouTube descriptions, published links, problems and the activity log.
- Buttons: edit title, move to front, remove, put back, pause and resume. They follow the schedule and the daily limit; there is no "upload now".
- `python tg_to_youtube.py --dashboard` opens it without connecting to Telegram or YouTube.

**Errors**

| Problem | Behaviour |
| --- | --- |
| Internet or YouTube server down | Retry with growing waits, resume where it stopped |
| Daily quota or channel limit reached | Keep the video, try at the next slot |
| Account or permission problem | Keep the video, log it clearly |
| YouTube rejects this video, or the file is corrupt | Set it aside as failed, use the next video |
| Telegram asks us to slow down | Wait as long as it asks |
| Telegram outage, expired login or lost access to the group | Keep the queue, retry every minute |
| Disk nearly full | Pause downloads |

**Render**
- `DEPLOY_RENDER.md` explains the move. The dashboard there needs a password. On the free plan the history and queue are kept in the owner's Telegram Saved Messages. They are saved before an upload can finish, and after a restart YouTube is asked whether an interrupted upload had arrived.

## Steps

1. Rewrite `tg_to_youtube.py` as a single script.
2. Write `test_tg_to_youtube.py`, with all network access blocked.
3. Test real video files with ffprobe, and the real Telethon and YouTube libraries against simulated replies.
4. Go live with the checklist below (needs the owner's accounts and internet permission).

## Go-live checklist

1. Install (already done on the development laptop): `python -m pip install telethon google-api-python-client google-auth-oauthlib`
   (optional, faster downloads: `cryptg`). FFmpeg must also be installed.
2. Put `client_secret.json` in this folder, and create a file named `.env`:

   ```
   TG_API_ID=12345
   TG_API_HASH=your_hash
   TG_CHANNEL=group_username_or_-100_id
   GEMINI_API_KEY=your_key
   ```

3. Edit the settings at the top of `tg_to_youtube.py`: `CHANNEL_HANDLE`, `TOPICS`, `BASE_HASHTAGS`.
4. Run `python tg_to_youtube.py` and log in to both services once.
5. New uploads are public (`PRIVACY`). Check the first ones in YouTube Studio.
6. `python tg_to_youtube.py --status` shows the queue and the next titles without connecting to anything.
   `python tg_to_youtube.py --retry-failed` puts failed videos back in the queue.

## Things only the account owner can fix

Written offline from general knowledge, so confirm each in the Google Cloud console.

- **Uploads locked to private.** Google locks API uploads to private for projects that have not passed its API audit. Public automatic publishing needs that audit. The script warns if YouTube returns "private" when "public" was requested.
- **Login expiring every 7 days.** This happens while the OAuth consent screen is in "Testing". Move it to "In production".
- **Upload quota.** Confirm the project's daily quota covers 7 uploads.
- **Videos over 15 minutes.** The YouTube channel must be phone-verified.
- **Rights.** Reposting other people's videos can bring copyright strikes, and three can close the channel. Repetitive reposted content can also be refused monetisation.
