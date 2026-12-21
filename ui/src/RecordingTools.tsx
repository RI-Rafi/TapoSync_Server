import { useEffect, useRef, useState } from "react";
import {
  ArrowDownToLine,
  ArrowUp,
  Check,
  ChevronRight,
  Folder,
  FolderOpen,
  HardDrive,
  X,
} from "lucide-react";

export const clipKey = (r) => [r.cam, r.start, r.id].join("/");
const two = (n) => String(n).padStart(2, "0");
export const stamp = (row) =>
  new Date(row.wall || row.start * 1000).toLocaleString("en-GB", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });

export function TimeDial({ time, change }) {
  const [h, m] = time.split(":").map(Number);
  const moving = useRef(null);
  const svg = useRef<SVGSVGElement>(null);
  function set(hour, minute) {
    const total = (hour * 60 + minute + 1440) % 1440;
    change(two(Math.floor(total / 60)) + ":" + two(total % 60));
  }
  function move(e) {
    const bounds = svg.current.getBoundingClientRect();
    const x = e.clientX - bounds.left - bounds.width / 2;
    const y = e.clientY - bounds.top - bounds.height / 2;
    const radius = (Math.hypot(x, y) * 100) / bounds.width;
    if (radius < 5) return;
    const angle = Math.atan2(x, -y) / (2 * Math.PI);
    const minute = (Math.round(angle * 60) + 60) % 60;
    if (!moving.current) {
      const hand = e.target.closest("[data-hand]")?.dataset.hand;
      moving.current = {
        hand: hand || (radius < 30 ? "hour" : "minute"),
        hour: h,
        // A tap on the dial selects a minute in the current hour.
        minute: hand === "minute" ? m : minute,
      };
    }
    const drag = moving.current;
    if (drag.hand === "minute") {
      // Keep each crossing of 12, even between React renders or on reversal.
      const delta = minute - drag.minute;
      if (delta < -30) drag.hour = (drag.hour + 1) % 24;
      if (delta > 30) drag.hour = (drag.hour + 23) % 24;
      drag.minute = minute;
      set(drag.hour, minute);
    } else {
      // Choose the closest hour on the 24-hour clock, including across noon.
      const hour = Math.round(angle * 12 - m / 60);
      drag.hour = (hour + 12 * Math.round((drag.hour - hour) / 12) + 24) % 24;
      set(drag.hour, m);
    }
  }
  function hand(unit, deg, length, value, max, color) {
    return (
      <g
        transform={"rotate(" + deg + ")"}
        data-hand={unit}
        tabIndex={0}
        role="slider"
        aria-label={"Recording " + unit}
        aria-valuemin={0}
        aria-valuemax={max}
        aria-valuenow={value}
        onKeyDown={(e) => {
          if (
            ["ArrowUp", "ArrowRight", "ArrowDown", "ArrowLeft"].includes(e.key)
          ) {
            e.preventDefault();
            const step = ["ArrowUp", "ArrowRight"].includes(e.key) ? 1 : -1;
            if (unit === "minute") set(h, m + step);
            else set(h + step, m);
          }
        }}
      >
        <line
          x1="0"
          y1="3"
          x2="0"
          y2={-length}
          stroke={color}
          strokeWidth={unit === "hour" ? 4 : 2.4}
          strokeLinecap="round"
        />
        <circle
          cy={-length}
          r="4"
          fill={color}
          stroke="#0b1420"
          strokeWidth="1.3"
        />
        <circle cy={-length} r="9" fill="transparent" />
      </g>
    );
  }
  return (
    <div className="time-dial">
      <svg
        ref={svg}
        viewBox="-50 -50 100 100"
        aria-label="Find a recording by time"
        onPointerDown={(e) => {
          if (e.button !== 0 || !e.isPrimary) return;
          e.preventDefault();
          e.currentTarget.setPointerCapture(e.pointerId);
          moving.current = null;
          move(e);
        }}
        onPointerMove={(e) => {
          if (e.currentTarget.hasPointerCapture(e.pointerId)) move(e);
        }}
        onLostPointerCapture={() => {
          moving.current = null;
        }}
      >
        <title>
          Drag the short hand for hours and the long hand for minutes
        </title>
        <circle r="49" fill="#101720" stroke="#354454" />
        {Array.from({ length: 60 }, (_, i) => (
          <line
            key={i}
            transform={"rotate(" + i * 6 + ")"}
            y1="-46"
            y2={i % 5 ? -44 : -41}
            stroke={i % 5 ? "#485565" : "#c7d6e8"}
            strokeWidth={i % 5 ? 0.85 : 1.5}
          />
        ))}
        {["12", "3", "6", "9"].map((t, i) => (
          <text
            key={t}
            textAnchor="middle"
            x={[0, 33, 0, -33][i]}
            y={[-30, 3, 36, 3][i]}
            fill="#becbdd"
            fontSize="9"
          >
            {t}
          </text>
        ))}
        {hand("minute", m * 6, 39, m, 59, "#63e6b4")}
        {hand("hour", (h % 12) * 30 + m / 2, 21, h, 23, "#88bbff")}
        <circle r="3.4" fill="#fff" stroke="#121b24" />
      </svg>
      <button
        type="button"
        title="Switch AM or PM"
        onClick={() => set(h + 12, m)}
      >
        {h < 12 ? "AM" : "PM"}
      </button>
    </div>
  );
}

export function SaveRecordings({
  destinations,
  refresh,
  items,
  cameras,
  external,
  close,
  bytes,
  api,
}) {
  const remote = destinations.tailnet;
  const [path, edit] = useState(destinations.last);
  const [mode, setMode] = useState("separate");
  const [index, include] = useState(false);
  const [target, choose] = useState(remote ? "browser" : "local");
  const [ticket, ready] = useState("");
  const [started, startedDownload] = useState(false);
  const [processed, progress] = useState(0);
  const [files, finish] = useState(0);
  const browser = target === "browser";
  const format = items.length === 1 && !index ? "MP4" : "ZIP";
  useEffect(() => {
    if (!ticket) return;
    const timeout = setTimeout(() => {
      ready("");
      fail("Download link expired. Confirm again to get a new one.");
    }, 60000);
    return () => clearTimeout(timeout);
  }, [ticket]);
  const revoked = target === "approved" && !destinations.approved;
  const [browse, show] = useState(null);
  const [error, fail] = useState("");
  const [batch, folder] = useState("");
  const [results, update] = useState({});
  const [busy, wait] = useState(false);
  const controller = useRef<AbortController>(null);
  useEffect(() => () => controller.current?.abort(), []);
  const groups = cameras
    .map((camera) => ({
      camera,
      rows: items
        .filter((r) => r.cam === camera.id)
        .sort((a, b) => a.start - b.start),
    }))
    .filter((g) => g.rows.length);
  const completed = Object.keys(results).length;
  const gaps = groups
    .flatMap(({ rows }) =>
      rows.slice(1).map((r, n) => r.start - rows[n].start - rows[n].seconds),
    )
    .filter((sec) => sec > 2);
  const seconds = Math.round(gaps.reduce((sum, n) => sum + n, 0));
  const copied = Object.values(results).filter((x) => x === "").length;
  async function open(value) {
    fail("");
    try {
      show(await api("recording-folders?path=" + encodeURIComponent(value)));
    } catch (e) {
      fail(e.message);
    }
  }
  async function submit(e) {
    e.preventDefault();
    if (revoked) return;
    const form = e.currentTarget;
    const password = form.elements.confirmPassword.value;
    form.elements.confirmPassword.value = "";
    controller.current = new AbortController();
    wait(true);
    fail("");
    show(null);
    try {
      const res = await fetch(
        remote ? "/api/tailnet-export" : "/api/save-recordings",
        {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-TapoSync": "1" },
          signal: controller.current.signal,
          body: JSON.stringify({
            ...(remote ? { target } : { folder: path.trim() }),
            mode,
            index,
            confirmPassword: password,
            cameras: Object.fromEntries(
              groups.map(({ camera, rows }) => [
                camera.id,
                rows.map((r) => [r.id, r.start]),
              ]),
            ),
          }),
        },
      );
      if (!res.ok) {
        const { detail } = await res.json();
        throw Error(
          typeof detail === "string"
            ? detail
            : "Check your selection and folder.",
        );
      }
      if (browser) {
        ready((await res.json()).url);
        return;
      }
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = "";
      for (;;) {
        const chunk = await reader.read();
        if (chunk.done)
          throw Error(
            "Transfer interrupted. Check the destination before retrying.",
          );
        buffer += chunk.value;
        const lines = buffer.split("\n");
        buffer = lines.pop();
        for (const line of lines) {
          const result = JSON.parse(line);
          if (result.failed) throw Error(result.failed);
          if (result.processed) progress(result.processed);
          if (result.stopped)
            throw Error(
              "Transfer stopped. Sign in again and check the destination.",
            );
          if (result.folder) folder(result.folder);
          if (result.id)
            update((prev) => ({ ...prev, [clipKey(result)]: result.error }));
          if (result.done) {
            finish(result.files);
            if (!remote) refresh();
            return;
          }
        }
      }
    } catch (e) {
      fail(
        controller.current.signal.aborted
          ? "Export stopped. Completed files remain in the destination."
          : e.message,
      );
    } finally {
      wait(false);
    }
  }
  return (
    <form className="save-recordings" onSubmit={submit}>
      <div className="row">
        <strong>
          {items.length} selected ·{" "}
          {bytes(items.reduce((sum, r) => sum + r.size, 0))}
        </strong>
        <small>Recorder time</small>
      </div>
      <div className="selected-times">
        {groups.map(({ camera, rows }) => (
          <div key={camera.id}>
            <div className="row summary">
              <strong>
                <i
                  className="camera-dot"
                  style={{ background: camera.color }}
                />
                {camera.name}
              </strong>
              <small>{rows.length} clips</small>
            </div>
            {rows.map((r) => (
              <div key={clipKey(r)}>
                <div className="row">
                  <span>{stamp(r)}</span>
                  <small>
                    {r.local
                      ? "Local"
                      : r.buffered
                        ? "RAM"
                        : r.providers
                            ?.split(",")
                            .map((p) =>
                              p === "mega" ? "MEGA" : "Google Drive",
                            )
                            .join(" / ")}
                  </small>
                  {results[clipKey(r)] === "" && <Check aria-label="Saved" />}
                </div>
                {results[clipKey(r)] && (
                  <small className="amber">{results[clipKey(r)]}</small>
                )}
              </div>
            ))}
          </div>
        ))}
      </div>
      {ticket || started ? (
        <div className="transfer-result">
          {ticket ? (
            <>
              <strong>Ready to download · {format}</strong>
              <small>
                Tap below within 60 seconds. Keep Tailscale connected and stay
                signed in until the download finishes.
              </small>
              <a
                className="primary"
                href={ticket}
                download
                onClick={() =>
                  setTimeout(() => {
                    ready("");
                    startedDownload(true);
                  }, 0)
                }
              >
                <ArrowDownToLine />
                Download {format}
              </a>
            </>
          ) : (
            <>
              <strong>Download requested</strong>
              <small>
                Check progress in your browser’s Downloads. Cancel there to stop
                the transfer. Keep Tailscale connected.
              </small>
            </>
          )}
        </div>
      ) : batch ? (
        <div className="transfer-result">
          <progress value={Math.max(processed, completed)} max={items.length} />
          <strong role="status">
            {busy && mode !== "separate"
              ? "Merging · " + processed + " of " + items.length + " processed"
              : (busy ? "Copying… " : "") +
                copied +
                " of " +
                items.length +
                " saved"}
            {completed > copied ? " · " + (completed - copied) + " failed" : ""}
          </strong>
          {files > 0 && (
            <small>
              {files} MP4 {files === 1 ? "file" : "files"}
              {index ? " · Timestamps.txt" : ""}
            </small>
          )}
          <small>{batch}</small>
        </div>
      ) : (
        <>
          <label>
            Output format
            <select
              value={mode}
              disabled={busy}
              onChange={(e) => setMode(e.target.value)}
            >
              <option value="separate">Save recordings separately</option>
              <option value="merge">Merge into one video per camera</option>
              <option value="sequences">Merge continuous sequences only</option>
            </select>
          </label>
          {mode !== "separate" && (
            <div className="export-note">
              <small>
                {mode === "merge"
                  ? "Skips gaps between clips."
                  : "Starts a new video for gaps or overlaps over 2 seconds."}{" "}
                Keeps original quality. Changes in video or audio format start a
                new file.
              </small>
              {!!gaps.length && (
                <small className="amber">
                  {gaps.length} {gaps.length === 1 ? "gap" : "gaps"} ·{" "}
                  {Math.floor(seconds / 3600)}h {Math.floor(seconds / 60) % 60}m{" "}
                  {seconds % 60}s without selected footage
                </small>
              )}
            </div>
          )}
          <label className="row">
            Include timestamp index (.txt)
            <input
              type="checkbox"
              checked={index}
              disabled={busy}
              onChange={(e) => include(e.target.checked)}
            />
          </label>
          {remote ? (
            <>
              <label>
                Save to
                <select
                  value={target}
                  disabled={busy}
                  onChange={(e) => choose(e.target.value)}
                >
                  <option value="browser">
                    This device · Browser downloads
                  </option>
                  <option value="approved" disabled={!destinations.approved}>
                    Recorder · Approved folder
                  </option>
                </select>
              </label>
              <small>
                {browser
                  ? format === "MP4"
                    ? "Downloads the original MP4 to this device."
                    : "Downloads one uncompressed ZIP. Extract it to play the videos and check for any missing clips."
                  : revoked
                    ? "Folder access was revoked. Select a different destination."
                    : "Copies files to the approved recorder folder."}{" "}
                Files are unencrypted.
              </small>
              {!destinations.approved && (
                <small>
                  To allow recorder saves, approve the last export folder in
                  Security on the recorder.
                </small>
              )}
            </>
          ) : (
            <>
              <label>
                Save to a folder on this recorder
                <div className="inline">
                  <input
                    required
                    placeholder="Choose an existing folder"
                    value={path}
                    disabled={busy}
                    onChange={(e) => edit(e.target.value)}
                  />
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => (browse ? show(null) : open(""))}
                  >
                    <FolderOpen />
                    {browse ? "Hide" : "Browse"}
                  </button>
                </div>
              </label>
              {browse && (
                <div className="folder-browser">
                  <div className="row">
                    <button
                      className="icon"
                      type="button"
                      disabled={!browse.path}
                      aria-label="Parent folder"
                      onClick={() => open(browse.parent)}
                    >
                      <ArrowUp />
                    </button>
                    <small>{browse.path || "Local drives"}</small>
                    <button
                      type="button"
                      disabled={!browse.path}
                      onClick={() => {
                        edit(browse.path);
                        show(null);
                      }}
                    >
                      Use folder
                    </button>
                  </div>
                  <div>
                    {browse.folders.map((f) => (
                      <button
                        key={f}
                        type="button"
                        className="ghost"
                        onClick={() => open(f)}
                      >
                        {browse.path ? <Folder /> : <HardDrive />}
                        {browse.path ? f.split("\\").at(-1) : f}
                        <ChevronRight />
                      </button>
                    ))}
                    {!browse.folders.length && <small>No subfolders</small>}
                  </div>
                </div>
              )}
              <small>
                Creates a new folder with unencrypted MP4s grouped by camera.
                The recorder remembers this location. Changing folders revokes
                remote folder access.
              </small>
            </>
          )}
          <label>
            Master password
            <input
              required
              name="confirmPassword"
              autoComplete="current-password"
              type="password"
              disabled={busy}
            />
          </label>
        </>
      )}
      {error && (
        <div className="hint amber" role="alert">
          {error}
        </div>
      )}
      {busy ? (
        <button type="button" onClick={() => controller.current.abort()}>
          <X />
          Stop export
        </button>
      ) : batch || ticket || started ? (
        <button type="button" className="primary" onClick={close}>
          Done
        </button>
      ) : (
        <div className="row">
          <button type="button" className="ghost" onClick={external}>
            Import external MP4
          </button>
          <button
            className="primary"
            type="submit"
            disabled={revoked || (!remote && !path.trim())}
          >
            <ArrowDownToLine />
            {browser ? "Prepare download" : "Import recordings"}
          </button>
        </div>
      )}
    </form>
  );
}
