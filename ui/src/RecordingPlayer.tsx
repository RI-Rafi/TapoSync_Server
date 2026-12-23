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
    const cleanup = () => {
      buffer.removeEventListener("updateend", finish);
      buffer.removeEventListener("error", finish);
      signal.removeEventListener("abort", finish);
    };
    const finish = (event) => {
      cleanup();
      if (event.type === "updateend") resolve();
      else reject(Error("Cannot append this clip."));
    };
    buffer.addEventListener("updateend", finish);
    buffer.addEventListener("error", finish);
    signal.addEventListener("abort", finish);
    try {
      operation();
    } catch (error) {
      cleanup();
      reject(error);
    }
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

const MiB = 1024 ** 2;
const aheadBudget = 32 * MiB;
const timelineLimit = 48 * MiB;

function gapLength(seconds: number) {
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return (
    (hours ? hours + "h " : "") +
    (hours || minutes ? minutes + "m " : "") +
    (seconds % 60) +
    "s"
  );
}

type Row = {
  id: number;
  cam: string;
  start: number;
  seconds: number;
  size: number;
  gap?: number;
  path?: string;
  continuous?: boolean;
};
type Part = {
  row: Row;
  from: number;
  end: number;
  next?: Row;
};
type Prepared = { part: Part; source?: Blob | string; error?: Error };

export default function RecordingPlayer({ clip, cameras }) {
  const video = useRef<HTMLVideoElement>(null);
  const [current, show] = useState<Row>(clip);
  const [continuous, follow] = useState(!!clip.continuous);
  const [session, start] = useState({
    row: clip,
    compatible: false,
    offset: 0,
  });
  const [status, describe] = useState("");
  const [error, fail] = useState("");
  const [speed, rate] = useState(1);
  const [next, queue] = useState<Row>(null);
  const jump = useRef<() => void>(null);
  // A rejected timeline stays off until this player closes, even after Next.
  const standard = useRef(false);
  const position = useRef(0);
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
    const { row, compatible, offset } = session;
    const controller = new AbortController();
    const { signal } = controller;
    const listen = (type, fn) => player.addEventListener(type, fn, { signal });
    const segments: Part[] = [];
    const prepared: Prepared[] = [];
    let active: Part = { row, from: 0, end: 0 };
    let objectUrl = "";
    let restarting = false;
    let waiting = false;
    let requested: Row = null;
    let wake: () => void;
    let timeline =
      continuous &&
      !compatible &&
      !standard.current &&
      !!window.MediaSource &&
      row.size <= timelineLimit;
    position.current = offset;
    show(row);
    queue(null);
    fail("");
    describe(
      compatible ? "Preparing compatibility playback…" : "Loading recording…",
    );

    // One producer per player. Wake on playback/seek/rate events, never poll
    // or run parallel speculative downloads against the cloud provider.
    const notify = () => wake?.();
    signal.addEventListener("abort", notify, { once: true });
    async function room(item: Row) {
      while (!signal.aborted) {
        const ahead = segments
          .slice(segments.indexOf(active) + 1)
          .map((s) => s.row)
          .concat(prepared.map((p) => p.part.row));
        const limit =
          player.playbackRate >= 8 ? 3 : player.playbackRate >= 3 ? 2 : 1;
        const bytes = ahead.reduce((sum, r) => sum + r.size, 0);
        if (!ahead.length && waiting) return;
        if (
          !player.paused &&
          !compatible &&
          ahead.length < limit &&
          bytes + item.size <= aheadBudget
        )
          return;
        await new Promise<void>((resolve) => {
          wake = resolve;
        });
        wake = null;
      }
      signal.throwIfAborted();
    }
    function identify() {
      if (timeline && segments.length) {
        let index = segments.length - 1;
        while (index > 0 && segments[index].from > player.currentTime + 0.001)
          index--;
        const part = segments[index];
        if (part && part !== active) {
          active = part;
          show(active.row);
          queue(active.next);
        }
      }
      if ((player.readyState >= 1 && !player.error) || player.currentTime > 0)
        position.current = Math.max(0, player.currentTime - active.from);
      notify();
    }
    function fallback() {
      if (signal.aborted || restarting) return;
      restarting = true;
      if (player.currentTime > 0) identify();
      if (timeline) standard.current = true;
      if (compatible) {
        fail("Unable to decode this recording. Try Save clip.");
        return;
      }
      start({
        row: active.row,
        compatible: !timeline,
        offset: position.current,
      });
    }
    function play(resume = 0) {
      player.playbackRate = player.defaultPlaybackRate;
      if (resume > 0) player.currentTime = resume;
      player.play().catch(() => {
        if (!signal.aborted && !player.error && player.paused)
          describe("Press play to continue.");
      });
    }
    function release() {
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = "";
    }
    async function successor(part: Part) {
      const item = await following(part.row, signal);
      signal.throwIfAborted();
      part.next = item;
      if (part === active) queue(item);
      return item;
    }
    async function original(item: Row) {
      const location = videoUrl(item, compatible ? "compatible" : "");
      if (!compatible && item.size > 128 * MiB) return location;
      const response = await checked(location, signal);
      const size = Number(response.headers.get("Content-Length"));
      const blob = await response.blob();
      if (!blob.size || (size && blob.size !== size))
        throw Error("The recording was interrupted. Try loading it again.");
      return blob.slice(0, blob.size, "video/mp4");
    }
    function advance() {
      waiting = true;
      notify();
      const ready = prepared.shift();
      if (!ready) {
        if (active.next) describe("Buffering…");
        return;
      }
      waiting = false;
      requested = null;
      timeline = false;
      segments.length = 0;
      active = ready.part;
      show(active.row);
      queue(active.next);
      position.current = active.row === row ? offset : 0;
      if (ready.error) {
        fail(ready.error.message);
        return;
      }
      release();
      player.src =
        typeof ready.source === "string"
          ? ready.source
          : (objectUrl = URL.createObjectURL(ready.source));
      play(position.current);
    }
    async function originals(first: Row) {
      let item = first;
      while (item && !signal.aborted) {
        await room(item);
        const part = { row: item, from: 0, end: 0 };
        const ready: Prepared = { part };
        try {
          ready.source = await original(item);
        } catch (err) {
          if (signal.aborted) return;
          ready.error = err;
        }
        if (signal.aborted) return;
        prepared.push(ready);
        if (waiting) advance();
        if (!continuous || ready.error) return;
        item = await successor(part);
        if (!item && waiting) describe("");
      }
    }
    jump.current = () => {
      if (!active.next || waiting) return;
      const target = segments.find((s) => s.row === active.next);
      if (target) player.currentTime = target.from;
      else {
        requested = active.next;
        advance();
      }
    };
    listen("error", fallback);
    listen("playing", () => {
      describe("");
      notify();
    });
    listen("waiting", () => describe("Buffering…"));
    listen("timeupdate", identify);
    listen("seeked", identify);
    listen("ratechange", notify);
    listen("ended", () => {
      describe("");
      if (
        !timeline &&
        active.row.seconds &&
        player.currentTime + 1 < active.row.seconds
      ) {
        fail("Playback stopped early. Try compatibility playback.");
        return;
      }
      if (continuous && active.next !== null) advance();
    });

    async function appendSeries() {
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
      let buffer: SourceBuffer, codecs: string;
      let item = row;
      while (item && !signal.aborted) {
        const from = segments.at(-1)?.end || 0;
        try {
          if (item !== row) {
            if (item.size > aheadBudget) throw Error("Large file");
            await room(item);
            // Evict played clips only, regardless of read-ahead depth.
            const index = segments.indexOf(active);
            if (index > 1) {
              const stale = segments.splice(0, index - 1).at(-1);
              await updated(buffer, signal, () => buffer.remove(0, stale.end));
            }
          }
          const response = await checked(videoUrl(item, "timeline"), signal);
          const spec = response.headers.get("X-Codecs");
          const mime = 'video/mp4; codecs="' + spec + '"';
          if (
            (codecs && codecs !== spec) ||
            !MediaSource.isTypeSupported(mime)
          ) {
            await response.body?.cancel();
            throw Error("Track change");
          }
          if (!buffer) {
            codecs = spec;
            buffer = media.addSourceBuffer(mime);
          }
          const bytes = await response.arrayBuffer();
          signal.throwIfAborted();
          // Anchor normalized fragments to the actual buffered end, not
          // the nominal camera cut time or a separate offset per track.
          buffer.timestampOffset = from;
          await updated(buffer, signal, () => buffer.appendBuffer(bytes));
          const ranges = buffer.buffered;
          const end = ranges.end(ranges.length - 1);
          if (end <= from || ranges.start(ranges.length - 1) > from + 0.05)
            throw Error("Discontinuous timestamps");
          const part = { row: item, from, end };
          segments.push(part);
          if (segments.length === 1) {
            active = part;
            play(offset);
          } else if (requested === item) {
            requested = null;
            waiting = false;
            player.currentTime = from;
          }
        } catch (err) {
          if (signal.aborted || restarting) return;
          standard.current = true;
          if (!segments.length || player.error || media.readyState !== "open") {
            fallback();
            return;
          }
          // Failure preparing a future file must not rewind a healthy clip.
          // Finish queued footage while the standard player prepares its first file.
          try {
            if (
              buffer.buffered.length &&
              buffer.buffered.end(buffer.buffered.length - 1) > from
            )
              await updated(buffer, signal, () =>
                buffer.remove(from, Infinity),
              );
            media.endOfStream();
          } catch {
            fallback();
            return;
          }
          return originals(item);
        }
        item = await successor(segments.at(-1));
      }
      if (!signal.aborted) media.endOfStream();
    }

    waiting = !timeline;
    (timeline ? appendSeries() : originals(row)).catch((e) => {
      if (signal.aborted || restarting) return;
      if (timeline && player.error) fallback();
      else fail(e.message);
    });
    return () => {
      controller.abort();
      prepared.length = 0;
      jump.current = null;
      player.pause();
      player.removeAttribute("src");
      player.load();
      release();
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
          <small className="amber">
            Gap before clip · {gapLength(current.gap)}
          </small>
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
              start({
                row: current,
                offset: position.current,
                compatible: session.compatible,
              })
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
                  start({
                    row: current,
                    offset: position.current,
                    compatible: session.compatible,
                  });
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
            start({
              row: current,
              offset: position.current,
              compatible: !session.compatible,
            })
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
