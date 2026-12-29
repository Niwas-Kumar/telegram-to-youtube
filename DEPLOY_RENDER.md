# Running the app on Render (free plan)

On Render the app runs without your laptop. The free plan has three weak points, and the app deals with them:

| Free plan | What the app does |
| --- | --- |
| Falls asleep after about 15 minutes without visitors | Visits its own address every 10 minutes |
| Has no disk, so every restart forgets everything | Keeps the history and queue as the file `tg2yt_history.json` in your Telegram "Saved Messages" |
| Has very little computing power | Converts to 720p, one video at a time, ahead of the schedule |

**Never delete `tg2yt_history.json` from your Saved Messages.** Without it the app cannot know what it has already
published.

Limits that remain: a restart costs about five minutes and the downloaded videos, very large or very long videos can be
too much for the server, and Render may change or stop the free plan. Free hours are enough for one app running all
month, so do not run a second free service in the same account.

## Before you start

- A Render account, connected to your GitHub account.
- The app is logged in to Telegram and YouTube on your computer.
- In Google Cloud, the OAuth consent screen is "In production". In "Testing" the YouTube login stops after 7 days.

## Steps

1. **Stop the app on your computer** if it is running (Ctrl+C). Then run in this folder:

   ```
   python tg_to_youtube.py --export
   ```

   This creates `render_secret.json` with your logins, history and queue, and shows the dashboard password. Write the
   password down. From now on the app does not start on this computer, because Telegram ends a login that is used in two
   places at once.
2. **On Render** choose New > Blueprint and select the repository. Render reads `render.yaml`. The first start fails
   because the secret file is still missing. That is expected.
3. Open the service, then Environment > Secret Files > Add. File name: `render_secret.json`. Contents: everything in the
   file from step 1. Save. The service starts again.
4. Open the service's address (`https://...onrender.com`). Any user name works; the password is the one from step 1. The
   page says "The app is starting" for about five minutes.
5. Check that `tg2yt_history.json` has appeared in your Saved Messages. Then delete `render_secret.json` from your
   computer.

Never put `render_secret.json` on GitHub. Whoever has it can use your Telegram and YouTube accounts.

## Later

- **Change the code or settings:** push to GitHub. Render restarts the app and it continues with the saved history.
- **Run it on your computer again:** suspend the service on Render, then `python tg_to_youtube.py --from-render`. It
  takes the history from Telegram.
- **A login has expired** (the Render log says so): suspend the service. On your computer delete `token.json` for YouTube
  or `tg.session` for Telegram. Run `python tg_to_youtube.py --from-render`, log in, stop it with Ctrl+C, run `--export`,
  replace the secret file on Render and resume the service.

## Paid plan with a disk

Faster, and the history does not depend on Telegram. In `render.yaml` set `plan: starter` and add:

```yaml
    disk:
      name: data
      mountPath: /data
      sizeGB: 10
    envVars:
      - key: DATA_DIR
        value: /data
```

Copy `tg2yt_history.json` safely first, and run `--from-render` and `--export` on your computer before the change, so that
the new disk starts with the current history.
