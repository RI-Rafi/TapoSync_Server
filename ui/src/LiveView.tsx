import { useEffect, useRef, useState } from "react";
import { Maximize, Radio, Volume2, VolumeX } from "lucide-react";

const mime = 'video/mp4; codecs="avc1.42E01E, mp4a.40.2"';

export default function LiveView({ id, remote }) {
  const video = useRef<HTMLVideoElement>(null);
  const [status, setStatus] = useState("Connecting…");
  const [muted, mute] = useState(true);
  const [attempt, retry] = useState(0);

  useEffect(() => {
    const player = video.current;
    if (!window.MediaSource || !MediaSource.isTypeSupported(mime)) {
      setStatus("Live view needs an H.264 browser such as Edge or Chrome.");
      return;
    }
    const controller = new AbortController();
    const { signal } = controller;
    const stream = new MediaSource();
    const url = URL.createObjectURL(stream);
    let timer;
    function stop(message, reconnect = true) {
      if (signal.aborted) return;
      controller.abort();
      player.pause();
      setStatus(message);
      if (reconnect) timer = setTimeout(() => retry((n) => n + 1), 4000);
    }
    async function start() {
      setStatus(remote ? "Connecting to Remote Tapo…" : "Connecting…");
      try {
        const response = await fetch("/api/live/" + id, {
          signal,
          cache: "no-store",
        });
        if (!response.ok) {
          const error = await response.json();
          stop(
            error.detail,
            response.status === 409 || response.status === 503,
          );
          return;
        }
        const buffer = stream.addSourceBuffer(mime);
        const reader = response.body.getReader();
        // Only read the next piece once the previous append has finished.
        const updated = () =>
          new Promise<void>((resolve) =>
            buffer.addEventListener("updateend", () => resolve(), {
              once: true,
              signal,
            }),
          );
        while (!signal.aborted) {
          const { done, value } = await reader.read();
          if (done || signal.aborted) break;
          buffer.appendBuffer(value);
          await updated();
          const ranges = buffer.buffered;
          if (!ranges.length) continue;
          const end = ranges.end(ranges.length - 1);
          if (end - player.currentTime > 2.5) player.currentTime = end - 0.6;
          if (end - ranges.start(0) > 30) {
            buffer.remove(0, end - 10);
            await updated();
          }
        }
      } catch {
        // A camera disconnect, session revocation or network error ends the stream.
      }
      stop("Live view interrupted. Reconnecting…");
    }
    player.addEventListener(
      "error",
      () => stop("Cannot decode this live stream.", false),
      { signal },
    );
    player.addEventListener("playing", () => setStatus(""), { signal });
    player.addEventListener("waiting", () => setStatus("Buffering…"), {
      signal,
    });
    stream.addEventListener("sourceopen", start, { once: true, signal });
    player.src = url;
    return () => {
      clearTimeout(timer);
      controller.abort();
      player.removeAttribute("src");
      player.load();
      URL.revokeObjectURL(url);
    };
  }, [id, attempt, remote]);

  return (
    <div className="live-view">
      <video ref={video} autoPlay playsInline muted={muted} />
      {remote && (
        <small>
          Automatic SD downloads for this camera wait while Live view is open.
          Unfinished clips retry afterward. Live video uses your internet
          connection outside the hourly limits.
        </small>
      )}
      <div className="row">
        {status ? (
          <small role="status">{status}</small>
        ) : (
          <span className="pill green">
            <Radio /> Live
          </span>
        )}
        <div className="inline">
          <button
            className="icon"
            aria-label={muted ? "Unmute" : "Mute"}
            onClick={() => mute(!muted)}
          >
            {muted ? <VolumeX /> : <Volume2 />}
          </button>
          <button
            className="icon"
            aria-label="Full screen"
            onClick={() => video.current.requestFullscreen()}
          >
            <Maximize />
          </button>
        </div>
      </div>
    </div>
  );
}
