# Running the app on Render

On Render the app runs day and night without your laptop. It needs a paid service with a disk.
A free service sleeps when nobody opens it, and it forgets the upload history at every restart. The app
visits its own address every 10 minutes, which prevents the sleeping. It cannot prevent the forgetting, so the
app refuses to start without a disk instead of publishing videos twice.

Expected cost: the "Starter" plan plus a 10 GB disk, roughly $10 a month. Check the current prices on
render.com before you confirm.

## Before you start

- A Render account and a GitHub account.
- The app works on your computer and is logged in to Telegram and YouTube.
- In Google Cloud, the OAuth consent screen is "In production". In "Testing" the YouTube login stops after 7 days.

## Steps

1. **Put the code on GitHub** in a new **private** repository. The `.gitignore` file in this folder lets only
   the code through. Never add `.env`, `token.json`, `client_secret.json`, `tg.session` or `render_secret.json`.
2. **Stop the app on your computer** (Ctrl+C), then run:

   ```
   python tg_to_youtube.py --export
   ```

   This creates `render_secret.json` with the logins, the upload history and the queue, and shows the
   dashboard password. Write the password down. From now on the app refuses to start on this computer,
   because two running copies would publish everything twice.
3. **On Render** choose New > Blueprint and select the repository. Render reads `render.yaml`. The first start
   fails because the secret file is still missing. That is expected.
4. Open the service, then Environment > Secret Files > Add. File name: `render_secret.json`. Contents: everything
   in the file from step 2. Save. The service starts again.
5. Open the service's address (`https://...onrender.com`). Any user name works; the password is the one from step 2.
6. Delete `render_secret.json` from your computer.

## Later

- **Change the code or settings:** push to GitHub. Render restarts the app; queue and history stay on the disk.
- **A login has expired:** the Render log says so. On your computer delete `moved_to_render.txt`. For YouTube also
  delete `token.json`; for Telegram delete `tg.session`. Stop the service on Render, start the app here, log in,
  stop it, run `--export`, and replace the secret file on Render. The history on Render is kept.
- **Back to your computer:** stop the service on Render first, then delete `moved_to_render.txt`. The history made
  on Render is on its disk (`/data/uploaded.json`): copy it here first, or videos will be published twice.
- **Converting is slow** on the small plan. A two-minute horizontal video can take many minutes. Videos are
  prepared ahead of their slot. If the service runs out of memory, choose the next larger plan.
