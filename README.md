# RADJU TAU — live voice streaming server

Built from scratch. Frederick speaks **live from his phone microphone**.
No music. Listeners hear his voice on the stream, and Zara Radio can play
the same stream inside its playlist.

## How it works

1. On the phone, open the **studio page**: `https://radju-tau.onrender.com/studio`
2. Enter the studio password, tap **GO LIVE**, allow the microphone, and speak.
3. Listeners open `https://radju-tau.onrender.com` and press play.
4. In Zara Radio, choose **List > Add Internet Radio**, set how long it
   should stay connected, and paste the stream address (the actual MP3
   stream, not an .m3u link):

   ```
   https://radju-tau.onrender.com/stream.mp3
   ```

When nobody is live, the stream carries silence, so Zara Radio and players
stay connected and ready. Tap **STOP** on the phone to go off air.

Only one phone can be live at a time, and only with the studio password.
Keep the password private — anyone who has it can go on air.

## Run it yourself

Needs Python 3 and ffmpeg.

```
STUDIO_PASSWORD=choose-a-password python3 server.py
```

Then open http://localhost:8000 (listener page) and
http://localhost:8000/studio (phone page). Note: phone browsers only allow
the microphone on an `https://` address (or localhost), so for real use the
server must be online with HTTPS, as on Render.

## Put it online free (Render)

Free account, no credit card. Deploy this folder — `render.yaml` and the
`Dockerfile` are ready; Render will ask you to set `STUDIO_PASSWORD`.
You get a permanent `https://radju-tau.onrender.com` link (if the name is
free). Limits of the free plan: the server sleeps after 15 minutes with no
one connected and takes about a minute to wake, so open the studio page a
minute before you want to speak; and the free workspace includes 5 GB of
bandwidth a month — at 128 kbps that is roughly 87 listener-hours a month.

If Zara Radio refuses the `https://` stream address, tell Muse: the server
then needs a plain `http://` address instead.
