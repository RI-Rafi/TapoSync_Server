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
  function set(hand, value) {
    if (hand === "hour") change(two((value + 24) % 24) + ":" + two(m));
    else change(two(h) + ":" + two((value + 60) % 60));
  }
  function move(e) {
    const bounds = svg.current.getBoundingClientRect();
    const x = e.clientX - bounds.left - bounds.width / 2;
    const y = e.clientY - bounds.top - bounds.height / 2;
    const radius = (Math.hypot(x, y) * 100) / bounds.width;
    if (radius < 5) return;
    if (!moving.current)
      moving.current = {
        hand:
          e.target.closest("[data-hand]")?.dataset.hand ||
          (radius < 30 ? "hour" : "minute"),
        hour: h,
      };
    const angle = Math.atan2(x, -y) / (2 * Math.PI);
    const drag = moving.current;
    if (drag.hand === "minute") set("minute", Math.round(angle * 60));
    else {
      // Choose the closest hour on the 24-hour clock, including across noon.
      const hour = Math.round(angle * 12 - m / 60);
      drag.hour = (hour + 12 * Math.round((drag.hour - hour) / 12) + 24) % 24;
      set("hour", drag.hour);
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
            set(
              unit,
              value + (["ArrowUp", "ArrowRight"].includes(e.key) ? 1 : -1),
            );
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
        onClick={() => set("hour", h + 12)}
      >
        {h < 12 ? "AM" : "PM"}
      </button>
    </div>
  );
}

export function SaveRecordings({
  items,
  cameras,
  external,
  close,
  bytes,
  api,
}) {
  const [path, edit] = useState("");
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
    const form = e.currentTarget;
    const password = form.elements.confirmPassword.value;
    form.elements.confirmPassword.value = "";
    controller.current = new AbortController();
    wait(true);
    fail("");
    show(null);
    try {
      const res = await fetch("/api/save-recordings", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-TapoSync": "1" },
        signal: controller.current.signal,
        body: JSON.stringify({
          folder: path.trim(),
          confirmPassword: password,
          cameras: Object.fromEntries(
            groups.map(({ camera, rows }) => [
              camera.id,
              rows.map((r) => [r.id, r.start]),
            ]),
          ),
        }),
      });
      if (!res.ok) {
        const { detail } = await res.json();
        throw Error(
          typeof detail === "string"
            ? detail
            : "Check your selection and folder.",
        );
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
          if (result.stopped)
            throw Error(
              "Transfer stopped. Sign in again and check the destination.",
            );
          if (result.folder) folder(result.folder);
          if (result.id)
            update((prev) => ({ ...prev, [clipKey(result)]: result.error }));
          if (result.done) return;
        }
      }
    } catch (e) {
      fail(
        controller.current.signal.aborted
          ? "Stopped. The current clip may finish copying."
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
      {batch ? (
        <div className="transfer-result">
          <progress value={completed} max={items.length} />
          <strong role="status">
            {busy ? "Copying… " : ""}
            {copied} of {items.length} saved
            {completed > copied ? " · " + (completed - copied) + " failed" : ""}
          </strong>
          <small>{batch}</small>
        </div>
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
            Creates a new folder with separate camera folders and unencrypted
            MP4s. Originals and backups stay in place.
          </small>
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
          Stop after current clip
        </button>
      ) : batch ? (
        <button type="button" className="primary" onClick={close}>
          Done
        </button>
      ) : (
        <div className="row">
          <button type="button" className="ghost" onClick={external}>
            Import external MP4
          </button>
          <button className="primary" type="submit" disabled={!path.trim()}>
            <ArrowDownToLine />
            Import recordings
          </button>
        </div>
      )}
    </form>
  );
}
