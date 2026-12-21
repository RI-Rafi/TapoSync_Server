import { useEffect, useRef, useState } from "react";
import { Download, SkipForward } from "lucide-react";
import { stamp } from "./RecordingTools";

async function checked(url, signal) {
  const res = await fetch(url, { cache: "no-store", signal });
  if (!res.ok)
    throw Error(
      (await res.json().catch(() => ({}))).detail ||
        "Recording unavailable. Try again.",
    );
  return res;
}

async function following(row, signal) {
  const params = new URLSearchParams({
    cam: row.cam,
    after: String(row.start),
    tie: String(row.id),
    limit: "1",
  });
  const [next] = await (await checked("/api/clips?" + params, signal)).json();
  if (!next) return null;
  const gap = Math.round(next.start - row.start - row.seconds);
  return { ...next, gap: gap > 2 ? gap : 0 };
}

function updated(buffer, signal, operation) {
  return new Promise<void>((resolve, reject) => {
    const finish = (event) => {
      buffer.removeEventListener("updateend", finish);
      buffer.removeEventListener("error", finish);
      signal.removeEventListener("abort", finish);
      if (event.type === "updateend") resolve();
      else reject(Error("Cannot append this clip."));
    };
    buffer.addEventListener("updateend", finish);
    buffer.addEventListener("error", finish);
    signal.addEventListener("abort", finish);
    operation();
  });
}

function videoUrl(row, mode = "") {
  const query = new URLSearchParams();
  if (row.start && row.cam) {
    query.set("cam", row.cam);
    query.set("start", String(row.start));
  }
  if (mode) query.set(mode, "true");
  return "/api/media/" + row.id + "/video?" + query;
}

export default function RecordingPlayer({ clip, cameras }) {
  const video = useRef<HTMLVideoElement>(null);
  const [current, show] = useState(clip);
  const [continuous, follow] = useState(!!clip.continuous);
  const [session, start] = useState<{
    row: typeof clip;
    compatible: boolean;
    standard?: boolean;
  }>({ row: clip, compatible: false });
  const [status, describe] = useState("");
  const [error, fail] = useState("");
  const [speed, rate] = useState(1);
  const [next, queue] = useState(null);
  const jump = useRef(null);
  function setSpeed(value) {
    try {
      video.current.defaultPlaybackRate = value;
      video.current.playbackRate = value;
      rate(value);
    } catch {
      fail("This browser cannot play at that speed. Choose a lower speed.");
    }
  }

  useEffect(() => {
    const player = video.current;
    const { row, compatible } = session;
    const controller = new AbortController();
    const { signal } = controller;
    let active = row,
      objectUrl = "",
      timeline = false;
    let timer;
    let retryStandard = false;
    const segments = [];
    const listen = (type, fn) => player.addEventListener(type, fn, { signal });
    function identify() {
      let index = segments.length - 1;
      while (index >= 0 && segments[index].from > player.currentTime + 0.001)
        index--;
      if (index < 0) return;
      const last = segments[index];
      if (active !== last.row) {
        active = last.row;
        show(active);
      }
      const nextPart = segments[index + 1];
      const candidate = nextPart?.row || last.next;
      queue(candidate || null);
      jump.current = () => {
        if (nextPart) player.currentTime = nextPart.from;
        else if (candidate) start({ row: candidate, compatible });
      };
    }
    function play(src) {
      player.src = src;
      player.playbackRate = player.defaultPlaybackRate;
      player.play().catch(() => {
        if (!signal.aborted && !player.error)
          describe("Press play to continue.");
      });
    }
    async function original() {
      const location = videoUrl(row, compatible ? "compatible" : "");
      const response = await checked(location, signal);
      const size = Number(response.headers.get("Content-Length"));
      if (!compatible && size > 128 * 1024 ** 2) {
        await response.body?.cancel();
        if (!signal.aborted) play(location);
      } else {
        const blob = await response.blob();
        if (signal.aborted) return;
        if (!blob.size || (size && blob.size !== size))
          throw Error("The recording was interrupted. Try loading it again.");
        objectUrl = URL.createObjectURL(blob.slice(0, blob.size, "video/mp4"));
        play(objectUrl);
      }
      if (!continuous) return;
      const upcoming = following(row, signal);
      listen("ended", async () => {
        if (player.currentTime + 1 < row.seconds) {
          fail("Playback stopped early. Try compatibility playback.");
          return;
        }
        const item = await upcoming.catch(() => null);
        if (!signal.aborted && item) start({ row: item, compatible });
      });
      const item = await upcoming;
      if (!signal.aborted && item) {
        jump.current = () => start({ row: item, compatible });
        queue(item);
      }
    }
    async function appendSeries() {
      // One SourceBuffer keeps the decoder, controls, fullscreen and playback rate
      // across files. Retain a short history and only fetch one successor ahead.
      let buffer, codecs;
      const media = new MediaSource();
      objectUrl = URL.createObjectURL(media);
      const opened = new Promise<void>((resolve) =>
        media.addEventListener("sourceopen", () => resolve(), {
          once: true,
          signal,
        }),
      );
      player.src = objectUrl;
      await opened;
      let entry = row;
      while (!signal.aborted) {
        let bytes;
        try {
          if (entry.size > 48 * 1024 ** 2) throw Error("Large file");
          const res = await checked(videoUrl(entry, "timeline"), signal);
          const spec = res.headers.get("X-Codecs");
          const mime = 'video/mp4; codecs="' + spec + '"';
          if (
            (codecs && codecs !== spec) ||
            !MediaSource.isTypeSupported(mime)
          ) {
            await res.body?.cancel();
            throw Error("Track change");
          }
          if (!buffer) {
            codecs = spec;
            buffer = media.addSourceBuffer(mime);
            buffer.mode = "sequence";
          }
          bytes = await res.arrayBuffer();
        } catch (err) {
          if (signal.aborted) return;
          if (!segments.length) throw err;
          // A track change, very large file or interrupted fetch can still use
          // native playback. Finish the current clip before switching players.
          listen("ended", () => start({ row: entry, compatible: false }));
          media.endOfStream();
          return;
        }
        if (signal.aborted) return;
        const from = segments.at(-1)?.end || 0;
        await updated(buffer, signal, () => buffer.appendBuffer(bytes));
        bytes = null;
        const ranges = buffer.buffered;
        const end = ranges.end(ranges.length - 1);
        if (end <= from || ranges.start(ranges.length - 1) > from + 0.35)
          throw Error("Discontinuous timestamps");
        const segment = { row: entry, from, end, next: null };
        segments.push(segment);
        if (segments.length === 1) {
          player.playbackRate = player.defaultPlaybackRate;
          player.play().catch(() => {
            if (!signal.aborted && !player.error)
              describe("Press play to continue.");
          });
        }
        identify();
        // A short clip may be consumed very quickly at 16x. Start fetching
        // its successor as soon as it is the current clip.
        while (!signal.aborted && player.currentTime + 0.05 < from) {
          await new Promise((resolve) => {
            timer = setTimeout(resolve, 100);
          });
        }
        if (signal.aborted) return;
        if (segments.length > 2) {
          const stale = segments.shift();
          await updated(buffer, signal, () => buffer.remove(0, stale.end));
        }
        segment.next = await following(entry, signal);
        if (signal.aborted) return;
        identify();
        if (!segment.next) {
          media.endOfStream();
          return;
        }
        entry = segment.next;
      }
    }
    show(row);
    queue(null);
    fail("");
    describe(
      compatible ? "Preparing compatibility playback…" : "Loading recording…",
    );
    const fallback = () => {
      if (signal.aborted || retryStandard) return;
      if (timeline) {
        retryStandard = true;
        start({ row: active, compatible: false, standard: true });
      } else if (!compatible) start({ row, compatible: true });
      else fail("Unable to decode this recording. Try Save clip.");
    };
    listen("error", fallback);
    listen("playing", () => describe(""));
    listen("waiting", () => describe("Buffering…"));
    listen("timeupdate", identify);
    listen("seeked", identify);
    listen("ended", () => {
      describe("");
      if (!timeline && row.seconds && player.currentTime + 1 < row.seconds)
        fail("Playback stopped early. Try compatibility playback.");
    });
    timeline =
      continuous &&
      !compatible &&
      !("standard" in session) &&
      !!window.MediaSource &&
      row.size <= 48 * 1024 ** 2;
    if (timeline) appendSeries().catch(fallback);
    else
      original().catch((e) => {
        if (!signal.aborted) fail(e.message);
      });
    return () => {
      controller.abort();
      clearTimeout(timer);
      player.pause();
      player.removeAttribute("src");
      player.load();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [session, continuous]);
  const camera = cameras.find((c) => c.id === current.cam);
  return (
    <div className="recording-player">
      <div className="row playback-title">
        <strong>
          {camera?.name} {current.start && " · " + stamp(current)}
        </strong>
        {current.gap > 0 && (
          <small className="amber">Gap before clip · {current.gap}s</small>
        )}
        {status && !error && <small role="status">{status}</small>}
      </div>
      <video
        controls
        playsInline
        preload="auto"
        ref={video}
        onRateChange={(e) => rate(e.currentTarget.playbackRate)}
      />
      {error && (
        <div className="hint amber" role="alert">
          {error}
          <button
            onClick={() =>
              start({ row: current, compatible: session.compatible })
            }
          >
            Retry
          </button>
        </div>
      )}
      <div className="row player-tools">
        <div
          role="group"
          aria-label="Playback speed"
          className="playback-speeds"
        >
          {[1, 2, 3, 4, 8, 16].map((n) => (
            <button
              key={n}
              aria-pressed={speed === n}
              onClick={() => setSpeed(n)}
            >
              {n}×
            </button>
          ))}
        </div>
        {clip.continuous && (
          <div className="inline">
            <label className="inline">
              <input
                type="checkbox"
                checked={continuous}
                onChange={(e) => {
                  start({ row: current, compatible: session.compatible });
                  follow(e.target.checked);
                }}
              />
              Continuous
            </label>
            <button
              className="icon"
              aria-label="Next recording"
              disabled={!next}
              title={next ? "Next · " + stamp(next) : "No next recording"}
              onClick={() => jump.current?.()}
            >
              <SkipForward />
            </button>
          </div>
        )}
      </div>
      <div className="row player-actions">
        <button
          onClick={() =>
            start({ row: current, compatible: !session.compatible })
          }
        >
          {session.compatible ? "Play original" : "Compatibility playback"}
        </button>
        <a
          href={videoUrl(current, "download")}
          download={
            current.path
              ?.split("/")
              .pop()
              .replace(/\.enc$/, "") || "recording.mp4"
          }
        >
          <Download />
          Save clip
        </a>
      </div>
    </div>
  );
}
