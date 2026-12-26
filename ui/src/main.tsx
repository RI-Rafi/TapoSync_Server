import { useEffect, useState, useRef } from "react";
import { createRoot } from "react-dom/client";
import {
  LayoutGrid,
  Cctv,
  Film,
  Activity,
  Cloud,
  HardDrive,
  SlidersHorizontal,
  ScrollText,
  Plus,
  ChevronRight,
  ChevronDown,
  ChevronLeft,
  ArrowUpRight,
  ArrowDownToLine,
  Check,
  X,
  Menu,
  Wifi,
  Globe2,
  CircleHelp,
  Bell,
  Play,
  ShieldCheck,
  Pin,
  Trash2,
  Square,
  SquareCheck,
  Clock3,
  Lock,
  CloudOff,
  Link2,
  CircleAlert,
  CalendarDays,
  CalendarClock,
  Settings2,
  Video,
  Monitor,
  Shield,
  FolderOpen,
  Pause,
  RefreshCw,
  Download,
  ListVideo,
  Save,
  Radio,
  History,
  Network,
  Camera,
  Cpu,
} from "lucide-react";
import "@fontsource-variable/inter";
import "@fontsource-variable/manrope";
import Remote from "./Remote";
import CameraArt from "./CameraArt";
import LiveView from "./LiveView";
import "./style.css";
import "./recordings.css";
import { TimeDial, SaveRecordings, clipKey, stamp } from "./RecordingTools";
import RecordingPlayer from "./RecordingPlayer";
import { Security, Gate, useAutoLock, Confirm } from "./Security";
import Weekly from "./Weekly";
import Backups from "./Backups";

const nav = [
  ["Overview", LayoutGrid],
  ["Cameras", Cctv],
  ["Recordings", Film],
  ["Bandwidth", Activity],
  ["Cloud backup", Cloud],
  ["Storage", HardDrive],
  ["Activity log", ScrollText],
  ["Host", Monitor],
  ["Security", Shield],
  ["Remote Tapo", Globe2],
  ["Recording Schedule", CalendarClock],
] as const;
const providers = { drive: "Google Drive", mega: "MEGA", none: "No cloud" };
const modes = {
  hybrid: "Hybrid Continuous",
  continuous: "Full backup",
  motion: "Motion only",
  off: "Local only",
};
const recordingModes = {
  local: "Local First",
  ram: "RAM First",
  cloud: "Cloud First",
};
const writers = { nut: "Standard NUT", fmp4: "Direct MP4" };
const writerHelp = {
  nut: "Stage footage in NUT and convert to MP4 after each clip. Default for existing cameras.",
  fmp4: "Write fragmented MP4 during capture. Local First avoids a second video write unless encryption is enabled.",
};
const recordingHelp = {
  local:
    "Record to disk from the start and keep the local MP4. Eligible clips also upload to the assigned account.",
  ram: "Process footage in RAM, then save the finished clip locally. Eligible clips also upload from that file.",
  cloud:
    "Upload eligible clips from RAM. Release the video after verification. Keep an SSD fallback during outages or memory pressure.",
};
const backupHelp = {
  hybrid:
    "Upload recent footage, then retain motion and nearby clips within the retention period.",
  continuous: "Upload every recording to the camera’s assigned account.",
  motion: "Upload motion events and nearby clips. Keep other footage locally.",
  off: "Keep all footage on the recorder. No cloud uploads.",
};
function ModePicker({ label, options, help, value, choose }) {
  const [preview, show] = useState("");
  return (
    <div className="mode-picker" role="group" aria-label={label}>
      <span>{label}</span>
      <div
        style={{
          gridTemplateColumns:
            Object.keys(options).length === 3
              ? "repeat(3,1fr)"
              : "repeat(2,1fr)",
        }}
      >
        {Object.keys(options).map((k) => (
          <button
            key={k}
            type="button"
            aria-pressed={k === value}
            aria-description={help[k]}
            onMouseEnter={() => show(k)}
            onMouseLeave={() => show("")}
            onFocus={() => show(k)}
            onBlur={() => show("")}
            onClick={() => choose(k)}
          >
            {options[k]}
          </button>
        ))}
      </div>
      <small>{help[preview || value]}</small>
    </div>
  );
}
const sources = {
  live: "Local RTSP",
  direct: "Remote Tapo",
  folder: "Export folder",
};
const palette = {
  Mint: "#63e6b4",
  Blue: "#70a8ff",
  Gold: "#f3bb5e",
  Violet: "#ad91ff",
  Coral: "#ff8373",
  Cyan: "#46d3ed",
  Pink: "#f48dc1",
  Lime: "#bbdc65",
};
function nextColor(cameras) {
  const colors = Object.values(palette);
  return (
    colors.find((v) => !cameras.some((c) => c.color === v)) ||
    colors[cameras.length % colors.length]
  );
}
const modelDefaults = {
  name: "",
  model: "C225",
  host: "",
  folder: "",
  enabled: false,
  source: "live",
  stream: "stream1",
  seconds: 30,
  audio: true,
  days: 3,
  mode: "hybrid",
  storage_mode: "local",
  recording_engine: "nut",
  engine_fallback: true,
  recent: 12,
  sensitivity: 50,
  schedule: [
    850,
    850,
    850,
    850,
    850,
    850,
    200,
    200,
    200,
    ...Array(8).fill(150),
    ...Array(6).fill(100),
    500,
  ],
};
const bytes = (n) =>
  n < 0
    ? "Unavailable"
    : n >= 1e9
      ? (n / 1e9).toFixed(2) + " GB"
      : n > 0
        ? (n / 1e6).toFixed(1) + " MB"
        : "0 GB";
const when = (t) =>
  new Date(t * 1000).toLocaleString("en-GB", {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
const age = (t) =>
  t >= 86400
    ? Math.floor(t / 86400) + "d " + Math.floor((t / 3600) % 24) + "h"
    : t >= 3600
      ? Math.floor(t / 3600) + "h " + Math.floor((t / 60) % 60) + "m"
      : t >= 60
        ? Math.floor(t / 60) + "m"
        : Math.max(0, t) + "s";
const title = (c) => c.name + " " + c.model;
async function api(url, body?) {
  const res = await fetch(
    "/api/" + url,
    body === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-TapoSync": "1" },
          body: JSON.stringify(body),
        },
  );
  const data = await res.json();
  if (!res.ok)
    throw Error(
      Array.isArray(data.detail)
        ? data.detail[0].loc.at(-1) + " · " + data.detail[0].msg
        : data.detail || "Request failed",
    );
  return data;
}
function Modal({ name, onClose, children }) {
  useEffect(() => {
    const esc = (e) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, []);
  return (
    <div
      className="mask"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <section
        className="dialog"
        role="dialog"
        aria-modal="true"
        aria-label={name}
      >
        <div className="row">
          <h2>{name}</h2>
          <button aria-label="Close" className="icon" onClick={onClose}>
            <X />
          </button>
        </div>
        {children}
      </section>
    </div>
  );
}
function Field({ name, des = "", children }) {
  return (
    <label>
      {name}
      {children}
      {des && <small>{des}</small>}
    </label>
  );
}
function Toggle({ name, v, set, desc = "" }) {
  return (
    <label className="row toggle">
      <span>
        {name}
        {desc && <small>{desc}</small>}
      </span>
      <input
        type="checkbox"
        checked={!!v}
        onChange={(e) => set(e.target.checked)}
      />
    </label>
  );
}
function form(obj, put) {
  const set = (k, v) => put((d) => ({ ...d, [k]: v }));
  return {
    // Native number inputs can silently step a focused value on a wheel or
    // trackpad gesture. Keep decimal drafts editable, including zero and .5.
    gigabytes: (key, label) => (
      <Field name={label}>
        <input
          type="text"
          inputMode="decimal"
          autoComplete="off"
          required
          value={obj[key] ?? ""}
          onChange={(e) => {
            const value = e.target.value.replace(",", ".");
            if (/^\d*\.?\d*$/.test(value)) set(key, value);
          }}
        />
      </Field>
    ),
    text: (k, n, placeholder = "", type = "text") => (
      <Field name={n}>
        <input
          type={type}
          autoComplete="off"
          value={obj[k] ?? ""}
          placeholder={placeholder}
          onChange={(e) =>
            set(k, type === "number" ? +e.target.value : e.target.value)
          }
        />
      </Field>
    ),
    select: (k, n, list) => (
      <Field name={n}>
        <select
          value={obj[k]}
          onChange={(e) =>
            set(
              k,
              typeof obj[k] === "number" ? +e.target.value : e.target.value,
            )
          }
        >
          {Object.entries(list).map(([id, v]) => (
            <option value={id} key={id}>
              {String(v)}
            </option>
          ))}
        </select>
      </Field>
    ),
    toggle: (k, n, desc = "") => (
      <Toggle name={n} desc={desc} v={obj[k]} set={(v) => set(k, v)} />
    ),
    set,
  };
}
const note = (
  <div className="hint">
    <CircleHelp />
    Save this source, then open Remote Tapo on the recorder laptop to select SD
    recordings. Enable automatic downloads to pair the camera for Live view on
    Overview. Hourly limits apply to automatic downloads only.
  </div>
);
function EngineSettings({ c, change }) {
  return (
    <>
      <ModePicker
        label="Recording engine"
        options={writers}
        help={writerHelp}
        value={c.recording_engine}
        choose={(v) => change("recording_engine", v)}
      />
      {c.recording_engine === "fmp4" && (
        <Toggle
          name="Automatic fallback to Standard NUT"
          desc="If Direct MP4 fails, keep using NUT until restart or an engine change."
          v={c.engine_fallback}
          set={(v) => change("engine_fallback", v)}
        />
      )}
    </>
  );
}
function EngineRow({ camera, save, local }) {
  const [options, set] = useState(camera);
  const dirty =
    options.recording_engine !== camera.recording_engine ||
    options.engine_fallback !== camera.engine_fallback;
  return (
    <section className="stack engine-row">
      <div className="row">
        <b>
          <i className="camera-dot" style={{ background: camera.color }} />{" "}
          {camera.name}
        </b>
        {local && (
          <button
            disabled={!dirty}
            onClick={() =>
              save("cameras/" + camera.id + "/engine", {
                recording_engine: options.recording_engine,
                engine_fallback: options.engine_fallback,
              })
            }
          >
            Apply
          </button>
        )}
      </div>
      {local ? (
        <EngineSettings
          c={options}
          change={(key, value) => set({ ...options, [key]: value })}
        />
      ) : (
        writers[camera.recording_engine]
      )}
      {camera.engine_warning && (
        <small className="amber">
          Using Standard NUT after a Direct MP4 failure.
        </small>
      )}
    </section>
  );
}
function CameraForm({ camera, close, save, st }) {
  const [c, put] = useState({ ...camera });
  const f = form(c, put);
  const dest = st.settings.routes[c.id] ?? st.settings.provider;
  return (
    <Modal name={c.id ? "Camera settings" : "Add camera"} onClose={close}>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          save(
            "cameras/" + (c.id || "new"),
            { ...c, enabled: c.source === "direct" ? false : c.enabled },
            close,
          );
        }}
      >
        <div className="two">
          {f.text("name", "Location", "Camera 1")}
          {f.text("model", "Model", "C225")}
        </div>
        <div className="palette" role="group" aria-label="Camera color">
          <span>Camera color</span>
          <div>
            {Object.entries(palette).map(([name, color]) => (
              <button
                key={color}
                type="button"
                title={name}
                aria-label={name}
                aria-pressed={c.color === color}
                style={{ backgroundColor: color }}
                onClick={() => f.set("color", color)}
              >
                {c.color === color && <Check />}
              </button>
            ))}
            <input
              type="color"
              aria-label="Custom camera color"
              title="Custom color"
              value={c.color}
              onChange={(e) => f.set("color", e.target.value)}
            />
          </div>
        </div>
        {f.select("source", "Recording source", sources)}
        {c.source === "direct" ? (
          note
        ) : c.source === "live" ? (
          <>
            <div className="two">
              {f.text("host", "Camera IPv4 address", "192.168.1.20")}
              {f.select("stream", "Stream", {
                stream1: "Main · original",
                stream2: "Secondary",
              })}
            </div>
            <div className="two">
              {f.text("user", "Camera account", c.auth ? "Saved" : "Username")}
              {f.text(
                "password",
                "Password",
                c.auth ? "Saved" : "Password",
                "password",
              )}
            </div>
            <small>
              Use the separate Camera Account under Advanced Settings in Tapo.
              Leave both fields empty to keep saved credentials.
            </small>
          </>
        ) : (
          <>
            {f.text("folder", "Folder on the recorder", "D:\\Tapo exports")}
            <small>
              Reads completed MP4, MKV, MOV or TS files. Include
              YYYY-MM-DD_HH-MM-SS in each filename or embed a creation time.
              Source files stay untouched.
            </small>
          </>
        )}
        {c.source !== "direct" &&
          f.toggle(
            "enabled",
            c.source === "live" ? "Enable recording" : "Watch for new exports",
          )}
        {c.source === "live" && /C225/i.test(c.model) && (
          <small>
            SD gap recovery · {c.recovery ? "Paired" : "Set up in Remote Tapo"}.
            Keep Local RTSP as the recording source. Changing the camera address
            or model removes the pairing.
          </small>
        )}
        <div className="two">
          {f.text("days", "Retention target (days)")}
          {c.source === "live" &&
            f.select("seconds", "Segment length", {
              10: "10 seconds",
              30: "30 seconds",
              60: "60 seconds",
            })}
        </div>
        {f.toggle("audio", "Record audio")}
        {c.source === "live" && <EngineSettings c={c} change={f.set} />}
        <ModePicker
          label="Recording storage"
          options={recordingModes}
          help={recordingHelp}
          value={c.storage_mode}
          choose={(v) => f.set("storage_mode", v)}
        />
        {c.storage_mode !== "local" && (
          <small>
            Shared buffer · {st.buffer.capacity} MB. Change the limit in
            Storage. A sudden shutdown can lose footage still in memory.
          </small>
        )}
        <ModePicker
          label="Cloud mode"
          options={modes}
          help={backupHelp}
          value={c.mode}
          choose={(v) => f.set("mode", v)}
        />
        {c.storage_mode === "cloud" && (
          <div className="hint">
            <Cloud />
            {c.mode === "off" || !st.linked.includes(dest)
              ? "No active cloud destination. Clips stay on disk until an account and backup mode are enabled."
              : providers[dest] +
                " · Verified uploads keep a local thumbnail. Clips outside the upload policy stay local. Cloud cleanup can remove the only video copy."}
          </div>
        )}
        {c.mode === "hybrid" && f.text("recent", "Keep all recent hours")}
        {c.source === "live" && (
          <Field name={"Motion sensitivity · " + c.sensitivity}>
            <input
              type="range"
              min="1"
              max="100"
              value={c.sensitivity}
              onChange={(e) => f.set("sensitivity", +e.target.value)}
            />
          </Field>
        )}
        <small>
          Local and cloud copies use the same target. Either can rotate earlier
          when its storage limit is reached.
        </small>
        <button className="primary">
          <Check />
          Save camera
        </button>
      </form>
    </Modal>
  );
}
function Graph({ camera, save, compact = false }) {
  const [week, setWeek] = useState(false);
  const [cur, setCur] = useState(new Date().getHours());
  const [values, set] = useState(camera.schedule);
  const [changed, dirty] = useState(false);
  const [scale, setScale] = useState(
    Math.max(1000, Math.ceil(Math.max(...values) / 500) * 500),
  );
  const ref = useRef(null),
    active = useRef(-1);
  const x = (i) => 36 + i * (768 / 23),
    y = (n) => 13 + 127 * (1 - n / scale);
  const line = values.map((n, i) => x(i) + "," + y(n)).join(" ");
  function change(i, n) {
    set((old) => old.map((v, k) => (k === i ? n : v)));
    dirty(true);
  }
  function drag(e) {
    if (active.current < 0) return;
    const b = ref.current.getBoundingClientRect();
    const v = ((140 - ((e.clientY - b.top) * 170) / b.height) * scale) / 127;
    change(
      active.current,
      Math.round(Math.min(scale, Math.max(0, v)) / 10) * 10,
    );
  }
  function apply() {
    save(
      "cameras/" + camera.id,
      { ...camera, [week ? "weekend" : "schedule"]: values },
      () => dirty(false),
    );
  }
  const gb = values.reduce((a, b) => a + b, 0) * 0.00045;
  return (
    <>
      <div className="row graphbar">
        <div className="inline">
          <span className="legend" />
          Download limit <span className="muted">kbps</span>
        </div>
        {!compact && (
          <div className="tabs">
            {["Daily", "Weekend"].map((n, i) => (
              <button
                key={n}
                className={!!i === week ? "active" : ""}
                onClick={() => {
                  if (changed && !confirm("Discard unsaved changes?")) return;
                  setWeek(!!i);
                  set(i ? camera.weekend || camera.schedule : camera.schedule);
                  dirty(false);
                }}
              >
                {n}
              </button>
            ))}
          </div>
        )}
        <div className="inline point">
          <strong>{String(cur).padStart(2, "0")}:00</strong>
          <input
            type="number"
            aria-label="Hourly cap"
            min={0}
            max={100000}
            value={values[cur]}
            onChange={(e) => {
              let n = Math.min(
                100000,
                Math.max(0, Math.round(+e.target.value)),
              );
              change(cur, n);
              if (n > scale) setScale(Math.ceil(n / 500) * 500);
            }}
          />{" "}
          kbps
        </div>
      </div>
      <div className="graphwrap">
        <svg
          ref={ref}
          className="graph"
          viewBox="0 0 820 170"
          preserveAspectRatio="none"
          onPointerDown={(e) => {
            const b = ref.current.getBoundingClientRect();
            active.current = Math.min(
              23,
              Math.max(
                0,
                Math.round(
                  ((((e.clientX - b.left) * 820) / b.width - 36) * 23) / 768,
                ),
              ),
            );
            setCur(active.current);
            e.currentTarget.setPointerCapture(e.pointerId);
            drag(e);
          }}
          onPointerMove={drag}
          onLostPointerCapture={() => (active.current = -1)}
        >
          <defs>
            <linearGradient id="mint" x2="0" y2="1">
              <stop stopColor="#48e6b0" stopOpacity=".22" />
              <stop offset="1" stopColor="#48e6b0" stopOpacity=".012" />
            </linearGradient>
          </defs>
          {[0, 1, 2, 3, 4].map((i) => (
            <line
              key={i}
              x1="36"
              x2="804"
              y1={y((i * scale) / 4)}
              y2={y((i * scale) / 4)}
              stroke="#30363e"
              strokeDasharray="4 4"
            />
          ))}
          <polygon points={"36,140 " + line + " 804,140"} fill="url(#mint)" />
          <polyline
            points={line}
            fill="none"
            stroke="var(--green)"
            strokeWidth={2}
            vectorEffect="non-scaling-stroke"
          />
          <line
            x1={x(cur)}
            x2={x(cur)}
            y1="9"
            y2="140"
            stroke="#85929f"
            strokeDasharray="3 4"
          />
        </svg>
        {[0, 1, 2, 3, 4].map((i) => (
          <span
            key={i}
            className="gy"
            style={{ top: y((i * scale) / 4) / 1.7 + "%" }}
          >
            {Math.round((i * scale) / 4)}
          </span>
        ))}
        {values.map((v, i) => (
          <div key={i}>
            <i
              className={"dot " + (cur === i ? "sel" : "")}
              style={{ left: x(i) / 8.2 + "%", top: y(v) / 1.7 + "%" }}
            />
            {(i % 3 === 0 || i === 23) && (
              <span
                className={i === 21 ? "gx penult" : "gx"}
                style={{ left: x(i) / 8.2 + "%" }}
              >
                {String(i).padStart(2, "0")}:00
              </span>
            )}
          </div>
        ))}
      </div>
      <div className="row graphbottom">
        <span>
          Daily capacity <b>{gb.toFixed(2)} GB</b>
        </span>
        {changed ? (
          <button className="primary small" onClick={apply}>
            <Save /> Save limits
          </button>
        ) : (
          <span className="muted">
            {compact ? "Drag points to edit" : "Zero pauses imports"}
          </span>
        )}
      </div>
      {!compact && (
        <>
          <div className="hours">
            {values.map((v, i) => (
              <button
                key={i}
                onClick={() => setCur(i)}
                className={cur === i ? "active" : ""}
              >
                <small>{String(i).padStart(2, "0")}:00</small>
                {v}
              </button>
            ))}
          </div>
          <div className="hint">
            <CircleHelp />
            Each point sets a maximum for one hour on the recorder clock. Daily
            settings apply every day until a separate weekend schedule is saved.
            Zero pauses reads. Limits apply to automatic SD downloads, gap
            recovery and watched folders. Manual transfers and live streams are
            unaffected.
          </div>
        </>
      )}
    </>
  );
}
function Card({ c, edit, play, overview, pair }) {
  const remote = c.source === "direct";
  const live = overview && (c.source === "live" || remote);
  const paired = remote ? c.automatic : c.enabled;
  const ready = [
    "Recording",
    "Idle",
    "Importing",
    "Waiting for events",
    "Checking SD card",
    "Downloading",
    "Checking recording",
    "Waiting for camera",
  ].includes(c.status);
  return (
    <section className={"camera " + (ready ? "ok" : "")}>
      <div className="picture">
        {(live ? paired : c.latest) ? (
          <button
            aria-label={live ? "Live view · " + c.name : "Play last recording"}
            className="poster"
            onClick={() =>
              play(
                live ? { live: c.id, name: c.name, remote } : { id: c.latest },
              )
            }
          >
            {c.latest && (
              <img src={"/api/media/" + c.latest + "/thumb"} alt="" />
            )}
            <Play />
            {live && <span className="live-label">Live view</span>}
          </button>
        ) : (
          <CameraArt round={c.model === "C210"} uid={c.id} />
        )}
        <div className="info">
          <div
            className={
              "pill " +
              (ready ? "green" : c.status === "Reconnecting" ? "amber" : "")
            }
          >
            <i />
            {c.status}
          </div>
          <h2>
            <i className="camera-dot" style={{ background: c.color }} />
            {c.name}
          </h2>
          <div className="muted model">Tapo {c.model}</div>
          <div className="inline source">
            {c.source === "live" ? (
              <Wifi />
            ) : c.source === "direct" ? (
              <Globe2 />
            ) : (
              <FolderOpen />
            )}
            {sources[c.source]}
            {c.source === "live" &&
              (c.engine_warning ? (
                <span className="amber"> · NUT fallback</span>
              ) : (
                " · " + writers[c.active_engine || c.recording_engine]
              ))}
            {c.recovery?.count > 0 &&
              " · " + c.recovery.seconds + "s pending recovery"}
          </div>
        </div>
      </div>
      <div className="row foot">
        <span className="inline">
          {c.source === "live" ? <Video /> : <History />}
          {c.source === "live"
            ? "Continuous · " + c.seconds + "s"
            : "Event recordings"}
        </span>
        {live && remote && !paired ? (
          pair ? (
            <button className="ghost" onClick={pair}>
              <Globe2 /> Pair for Live view
            </button>
          ) : (
            <small>Pair on the recorder for Live view</small>
          )
        ) : (
          <button className="ghost" onClick={() => edit(c)}>
            <Settings2 />
            {c.auth || c.folder || c.automatic ? "Configure" : "Set up"}
          </button>
        )}
      </div>
    </section>
  );
}
function BufferStatus({ buffer }) {
  return (
    <div className="buffer-status">
      <div className="row">
        <span className="inline">
          <Cpu /> RAM buffer
        </span>
        <span>
          {(buffer.used / 1048576).toFixed(1)} / {buffer.capacity} MB
        </span>
      </div>
      <div className="track">
        <i
          style={{
            width:
              Math.min(100, (buffer.used / 1048576 / buffer.capacity) * 100) +
              "%",
          }}
        />
      </div>
      <small>
        {buffer.battery
          ? "Low battery · using disk"
          : buffer.low
            ? "Low memory · using disk"
            : buffer.pending + " awaiting upload"}{" "}
        · {buffer.fallback} on SSD fallback
      </small>
    </div>
  );
}
function StorageBar({ cameras, provider, worker, used, limit }) {
  const parts = cameras
    .map((c) => ({
      ...c,
      size: provider === "disk" ? c.size : worker.byCamera[c.id] || 0,
    }))
    .filter((c) => c.size > 0);
  return (
    <>
      <div className="row number">
        <span>
          <b>{bytes(used)}</b> / {limit} GB
        </span>
        <span>{Math.round((used * 100) / 1e9 / limit)}%</span>
      </div>
      <div className="track" aria-hidden="true">
        {parts.map((c) => (
          <i
            key={c.id}
            title={c.name + " · " + bytes(c.size)}
            style={{
              background: c.color,
              width: (100 * c.size) / Math.max(used, limit * 1e9) + "%",
            }}
          />
        ))}
      </div>
      {parts.length > 0 && (
        <ul className="storage-key">
          {parts.map((c) => (
            <li key={c.id}>
              <i className="camera-dot" style={{ background: c.color }} />
              <span title={title(c)}>{c.name}</span>
              <span>{bytes(c.size)}</span>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
const uploadProfiles = {
  conservative: "Conservative",
  balanced: "Balanced",
  performance: "Performance",
};
const profileHelp = {
  conservative:
    "One upload at a time for this provider. Leaves more resources for other work.",
  balanced:
    "Starts with one upload. Tries a second during sustained backlogs when the recorder has capacity.",
  performance:
    "Shorter pauses and earlier parallel uploads. Uses more network and CPU capacity.",
};

function CloudActivity({ worker, now }) {
  const {
    uploads = 0,
    bytes: sent = 0,
    deletions = 0,
    failures = 0,
  } = worker.today;
  const seconds = Math.max(0, worker.retryAt - now);
  const c = worker.controller;
  const paused = worker.status !== "Connected";
  return (
    <div className="cloud-activity">
      <div className="row controller-state">
        <b className={paused ? "amber" : ""}>{c.mode}</b>
        <span>{c.adaptive ? uploadProfiles[c.profile] : "Manual"}</span>
      </div>
      <div className="row">
        <span>
          {c.net == null
            ? "Sampling…"
            : c.net > 0
              ? c.net + " fewer / h"
              : c.net < 0
                ? -c.net + " more / h"
                : "Queue steady"}
        </span>
        <b>
          {!worker.queue
            ? "Queue empty"
            : !paused && c.eta != null
              ? "~" + age(Math.max(1, c.eta)) + " left"
              : "ETA pending"}
        </b>
      </div>
      <details className="transfer-metrics">
        <summary>Transfer details</summary>
        <div className="row">
          <span>Provider</span>
          <b>{paused ? worker.status : c.health}</b>
        </div>
        <div className="row">
          <span>Active uploads</span>
          <b>
            {c.workers} / {c.slots}
          </b>
        </div>
        <div className="row">
          <span>Request target</span>
          <b>{c.target} ops/s</b>
        </div>
        {c.net != null && (
          <>
            <div className="row">
              <span>Upload speed</span>
              <b>{c.mbps} Mbps</b>
            </div>
            <div className="row">
              <span>Incoming clips</span>
              <b>{c.incoming} / h</b>
            </div>
            <div className="row">
              <span>Uploaded</span>
              <b>{c.uploads} / h</b>
            </div>
            <div className="row">
              <span>Deleted</span>
              <b>{c.deletes} / h</b>
            </div>
          </>
        )}
        <small>
          Rates use up to five recent minutes. Time remaining includes incoming
          clips.
        </small>
      </details>
      <div className="row">
        <b>Today</b>
        <span>{bytes(sent)} uploaded</span>
      </div>
      <div className="cloud-counts">
        <span>
          <b>{uploads}</b> uploads
        </span>
        <span>
          <b>{deletions}</b> deletions
        </span>
        <span className={failures ? "amber" : ""}>
          <b>{failures}</b> failures
        </span>
      </div>
      <small>
        {worker.reserve} GB reserved · {worker.interval}s minimum gap
      </small>
      {seconds > 0 && (
        <small className="amber">
          Automatic retry in {Math.floor(seconds / 60)}m {seconds % 60}s · Queue
          retained
        </small>
      )}
      {worker.status === "Quota reached" && (
        <small className="amber">
          Storage limit or reserve reached. Check free space, protected clips
          and automatic cleanup.
        </small>
      )}
      {worker.uploadFrom > 0 && (
        <small>Uploading recordings from {when(worker.uploadFrom)}</small>
      )}
    </div>
  );
}

function Usage({ st, go, save }) {
  const s = st.settings,
    active = Object.keys(st.clouds).filter(
      (p) =>
        st.clouds[p].used > 0 ||
        st.linked.includes(p) ||
        st.cameras.some(
          (c) => c.mode !== "off" && (s.routes[c.id] ?? s.provider) === p,
        ),
    );
  return (
    <section className="usage panel">
      <div className="row">
        <h2>Storage</h2>
        <button
          className="icon"
          aria-label="Storage settings"
          onClick={() => go(5)}
        >
          <ArrowUpRight />
        </button>
      </div>
      {["disk", ...(active.length ? active : ["none"])].map((p, i) => {
        const linked = st.linked.includes(p),
          n = i ? (p === "none" ? "Cloud backup" : providers[p]) : "Local disk",
          worker = st.clouds[p] || {};
        const used = i ? worker.used || 0 : st.used,
          limit =
            i && linked
              ? Number((worker.limit - worker.reserve).toPrecision(10))
              : s.local_gb;
        return (
          <div key={n} className="usageblock">
            <div className="inline usage-title">
              <span className={"sq " + (i ? "blue" : "")}>
                {i ? <Cloud /> : <HardDrive />}
              </span>
              <div>
                <h3>{n}</h3>
                <small>
                  {i
                    ? (worker.status || "No account selected") +
                      (worker.queue ? " · " + worker.queue + " queued" : "")
                    : st.free < 0
                      ? "Drive unavailable"
                      : s.reserve + " GB reserved"}
                </small>
              </div>
              {i > 0 && linked && st.local && (
                <button
                  className="clear-queue"
                  type="button"
                  disabled={!worker.queue}
                  aria-label={"Clear " + n + " queue"}
                  title={
                    "Keep existing files and upload new footage only to " + n
                  }
                  onClick={() =>
                    save(
                      "clear-queue/" + p,
                      {},
                      undefined,
                      "Clear the " +
                        n +
                        " upload queue for all assigned cameras? " +
                        worker.queue +
                        " queued at last refresh. This skips older recordings, including SD footage imported later. Only clips starting after confirmation will upload. Local files and existing cloud copies keep their normal retention. Active uploads may finish.",
                    )
                  }
                >
                  Clear queue
                </button>
              )}
            </div>
            {i && !linked ? (
              <button className="outline" onClick={() => go(4)}>
                <Link2 />
                Connect cloud
              </button>
            ) : (
              <StorageBar
                cameras={st.cameras}
                provider={p}
                worker={worker}
                used={used}
                limit={limit}
              />
            )}
            {i > 0 && linked && <CloudActivity worker={worker} now={st.now} />}
          </div>
        );
      })}
      {st.cameras.some((c) => c.storage_mode !== "local") && (
        <BufferStatus buffer={st.buffer} />
      )}
    </section>
  );
}
function Events({ st, short = false }) {
  return (
    <div>
      {st.events.slice(0, short ? 4 : 80).map((e) => (
        <div className="event" key={e.id}>
          <span className={"sq " + (e.kind === "warning" ? "amber" : "")}>
            {e.kind === "warning" ? <CircleAlert /> : <Activity />}
          </span>
          <div>
            <b>{st.cameras.find((c) => c.id === e.cam)?.name || "System"}</b>{" "}
            <span className="muted">{e.msg}</span>
          </div>
          <small>{when(e.ts)}</small>
        </div>
      ))}
    </div>
  );
}
function ImportEvent({ cameras, close, done }) {
  const options = [...cameras].sort(
    (a, b) => Number(a.source === "live") - Number(b.source === "live"),
  );
  const [cam, set] = useState(options[0].id),
    [file, choose] = useState(null),
    [start, stamp] = useState(""),
    [busy, wait] = useState(false),
    [error, fail] = useState("");
  async function submit(e) {
    e.preventDefault();
    wait(true);
    fail("");
    try {
      const t = Math.round(new Date(start).getTime() / 1000);
      const res = await fetch("/api/import/" + cam + "?start=" + t, {
        method: "POST",
        headers: { "X-TapoSync": "1", "Content-Type": "video/mp4" },
        body: file,
      });
      if (!res.ok) throw Error((await res.json()).detail);
      done();
    } catch (e) {
      fail(e.message);
    } finally {
      wait(false);
    }
  }
  function pick(f) {
    choose(f);
    const m = f?.name.match(
      /(20\d\d)[_ -]?(\d\d)[_ -]?(\d\d)[_ T-]?(\d\d)[_.-]?(\d\d)[_.-]?(\d\d)/,
    );
    stamp(
      m
        ? m[1] + "-" + m[2] + "-" + m[3] + "T" + m[4] + ":" + m[5] + ":" + m[6]
        : "",
    );
  }
  return (
    <Modal name="Import event" onClose={close}>
      <form onSubmit={submit}>
        <small>
          Download the SD event in the Tapo app and save it to your device.
          Select that MP4 here to archive it with its original start time.
        </small>
        <Field name="Camera">
          <select value={cam} onChange={(e) => set(e.target.value)}>
            {options.map((c) => (
              <option key={c.id} value={c.id}>
                {title(c)}
              </option>
            ))}
          </select>
        </Field>
        <Field name="Tapo export · up to 512 MB">
          <input
            required
            type="file"
            accept=".mp4,video/mp4"
            onChange={(e) => pick(e.target.files[0])}
          />
        </Field>
        <Field name="Recording start · device local time">
          <input
            required
            type="datetime-local"
            step="1"
            value={start}
            onChange={(e) => stamp(e.target.value)}
          />
        </Field>
        <small>
          Manual imports transfer immediately. The hourly schedule applies to
          automatic SD transfers and watched folders.
        </small>
        {error && <div className="hint amber">{error}</div>}
        <button className="primary" disabled={!file || busy}>
          <ArrowDownToLine />
          {busy ? "Importing…" : "Import recording"}
        </button>
      </form>
    </Modal>
  );
}
function RecordingCalendar({ cam, kind, day, choose, close }) {
  const [month, move] = useState(day.slice(0, 7)),
    [calendar, update] = useState(null),
    [error, fail] = useState("");
  useEffect(() => {
    let current = true;
    const load = async () => {
      try {
        const data = await api(
          "recording-days?" + new URLSearchParams({ cam, kind, month }),
        );
        if (current) {
          update(data);
          fail("");
        }
      } catch (e) {
        if (current) fail(e.message);
      }
    };
    load();
    const timer = setInterval(load, 10000);
    return () => {
      current = false;
      clearInterval(timer);
    };
  }, [cam, kind, month]);
  const first = calendar && new Date(calendar.month + "-01T12:00:00");
  const adjacent = (step) => {
    const d = new Date(first);
    d.setMonth(d.getMonth() + step);
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0");
  };
  return (
    <Modal name="Recording calendar" onClose={close}>
      {error && <p role="alert">{error}</p>}
      {!calendar && !error && <p>Loading dates…</p>}
      {calendar && (
        <div className="recording-calendar">
          <div className="row">
            <button
              className="icon"
              aria-label="Previous month"
              onClick={() => move(adjacent(-1))}
            >
              <ChevronLeft />
            </button>
            <strong aria-live="polite">
              {first.toLocaleDateString("en-GB", {
                month: "long",
                year: "numeric",
              })}
            </strong>
            <button
              className="icon"
              aria-label="Next month"
              onClick={() => move(adjacent(1))}
            >
              <ChevronRight />
            </button>
          </div>
          <div className="month-days">
            {["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"].map((d) => (
              <span key={d}>{d}</span>
            ))}
            {Array.from({ length: (first.getDay() + 6) % 7 }, (_, i) => (
              <i key={i} />
            ))}
            {Array.from(
              {
                length: new Date(
                  first.getFullYear(),
                  first.getMonth() + 1,
                  0,
                ).getDate(),
              },
              (_, i) => {
                const iso =
                  calendar.month + "-" + String(i + 1).padStart(2, "0");
                const count = calendar.days[iso] || 0;
                const hint =
                  iso +
                  " · " +
                  count +
                  (count === 1 ? " recording" : " recordings");
                return (
                  <button
                    key={iso}
                    title={hint}
                    aria-label={hint}
                    disabled={!count}
                    aria-pressed={day === iso}
                    aria-current={calendar.today === iso ? "date" : undefined}
                    onClick={() => choose(iso)}
                  >
                    {i + 1}
                  </button>
                );
              },
            )}
          </div>
          <small>
            <i />
            Matching recordings on the server or in the cloud
          </small>
          <div className="row">
            <button className="ghost" onClick={() => move("")}>
              This month
            </button>
            <button onClick={() => choose("")}>All dates</button>
          </div>
        </div>
      )}
    </Modal>
  );
}

function Archive({
  st,
  down,
  refreshState,
  save,
  play,
  selected,
  select,
  external,
  imported,
  tell,
}) {
  const [cam, set] = useState(""),
    [day, date] = useState(""),
    [time, seek] = useState(""),
    [kind, filter] = useState(""),
    [rows, list] = useState([]),
    [pages, paginate] = useState([]),
    [calendar, showCalendar] = useState(false),
    [saving, review] = useState(false),
    [revision, reload] = useState(0),
    [loading, wait] = useState(true),
    [error, fail] = useState("");
  const deletable = (r) => st.local && r.local && !r.pin && !r.buffered;
  const canExport = st.local || (!down && st.exports.tailnet);
  const marked = new Set(selected.map(clipKey));
  const removable = selected.filter(deletable);
  const all = rows.length > 0 && rows.every((r) => marked.has(clipKey(r)));
  const hint = selected.length
    ? st.local
      ? "Import selected recordings into a folder on this recorder"
      : "Download selected recordings over Tailscale"
    : "Import event · Add an MP4 from your device to Recordings. Select clips to copy them to a recorder folder.";
  function change(next) {
    paginate(next);
  }
  function choose(value) {
    date(value);
    if (!value) seek("");
    change([]);
    showCalendar(false);
  }
  function at(value) {
    if (!day && value) date(st.recorderTime.slice(0, 10));
    seek(value);
    change([]);
  }
  function toggle(items) {
    const keys = new Set(items.map(clipKey));
    const next = items.every((r) => marked.has(clipKey(r)))
      ? selected.filter((r) => !keys.has(clipKey(r)))
      : [...selected, ...items.filter((r) => !marked.has(clipKey(r)))];
    if (next.length > 1000)
      return tell("Import up to 1,000 recordings at a time.");
    select(next);
  }
  const query = new URLSearchParams({
    cam,
    day,
    kind,
    at: time,
    [time ? "after" : "before"]: pages.at(-1) || "0",
    tie: pages.at(-2) || "0",
  }).toString();
  function refresh() {
    reload((n) => n + 1);
  }
  function remove(items) {
    const clips = items.map(({ id, cam, start, providers }) => ({
      id,
      cam,
      start,
      backed: !!providers,
    }));
    const count = clips.filter((r) => !r.backed).length;
    const target =
      items.length === 1
        ? (st.cameras.find((c) => c.id === items[0].cam)?.name ||
            items[0].cam) +
          " · " +
          stamp(items[0])
        : items.length +
          " selected recordings across all pages (" +
          st.cameras
            .filter((c) => items.some((r) => r.cam === c.id))
            .map(
              (c) =>
                c.name + " × " + items.filter((r) => r.cam === c.id).length,
            )
            .join(", ") +
          ")";
    save(
      "delete-local",
      { clips },
      () => {
        const removed = new Set(items.map(clipKey));
        select((old) => old.filter((r) => !removed.has(clipKey(r))));
        refresh();
      },
      "Delete the local video for " +
        target +
        " (" +
        bytes(items.reduce((sum, r) => sum + r.size, 0)) +
        ")? Google Drive, MEGA and camera SD cards are unchanged. " +
        (count
          ? count +
            (count === 1 ? " clip has" : " clips have") +
            " no verified cloud copy. Deleting will remove the only copy in TapoSync and cancel any queued upload for those clips."
          : "You can still play the cloud copies in Recordings."),
    );
  }
  useEffect(() => {
    let active = true;
    let timer;
    const abort = new AbortController();
    wait(true);
    async function load() {
      try {
        const response = await fetch("/api/clips?" + query, {
          signal: abort.signal,
        });
        const data = await response.json();
        if (!response.ok)
          throw Error(data.detail || "Unable to load recordings.");
        if (!active) return;
        fail("");
        list(data);
        const fresh = new Map(data.map((r) => [clipKey(r), r]));
        select((old) =>
          old.length
            ? old.map((item) => fresh.get(clipKey(item)) || item)
            : old,
        );
        if (!data.length && pages.length) change(pages.slice(0, -2));
      } catch (e) {
        if (active) {
          list([]);
          fail(e.message);
        }
      } finally {
        if (active) {
          wait(false);
          if (!selected.length) timer = setTimeout(load, 6000);
        }
      }
    }
    timer = setTimeout(load, time ? 100 : 0);
    return () => {
      active = false;
      abort.abort();
      clearTimeout(timer);
    };
  }, [query, revision, imported, !!selected.length]);
  function openImport() {
    if (selected.length && !canExport)
      return tell("Reconnect to the recorder to export.");
    if (selected.length) review(true);
    else external();
  }
  return (
    <>
      <div className="archive-head">
        <div className="archive-title">
          <h1>Recordings</h1>
          <p>Drag either hand or enter a time to find footage.</p>
        </div>
        <TimeDial time={time || st.recorderTime.slice(11, 16)} change={at} />
        <div className="import-arrow">
          <button
            className="primary"
            aria-label={
              selected.length ? "Import selected recordings" : "Import event"
            }
            aria-describedby="import-help"
            onClick={openImport}
          >
            <ArrowDownToLine />
          </button>
          <span role="tooltip" id="import-help">
            {hint}
          </span>
        </div>
        <select
          className="camera-select"
          aria-label="Camera"
          value={cam}
          onChange={(e) => {
            set(e.target.value);
            change([]);
          }}
        >
          <option value="">All cameras</option>
          {st.cameras.map((c) => (
            <option key={c.id} value={c.id}>
              {title(c)}
            </option>
          ))}
        </select>
        <select
          className="kind-select"
          value={kind}
          aria-label="Filter"
          onChange={(e) => {
            filter(e.target.value);
            change([]);
          }}
        >
          <option value="">All recordings</option>
          <option value="motion">Motion events</option>
          <option value="recovered">Recovered from SD</option>
          <option value="pin">Protected</option>
        </select>
        <button
          className="archive-date"
          aria-haspopup="dialog"
          onClick={() => showCalendar(true)}
        >
          <CalendarDays />
          {day
            ? new Date(day + "T12:00:00").toLocaleDateString("en-GB", {
                day: "numeric",
                month: "short",
                year: "numeric",
              })
            : "All dates"}
          <ChevronDown />
        </button>
        <div className="archive-time">
          <input
            aria-label="Recording time"
            title="Recorder time · hour and minute"
            type="time"
            step="60"
            value={time}
            onChange={(e) => at(e.target.value)}
          />
          {time && (
            <button
              className="icon"
              aria-label="Clear time"
              onClick={() => at("")}
            >
              <X />
            </button>
          )}
        </div>
      </div>
      {saving && canExport && (
        <Modal name="Import recordings" onClose={() => review(false)}>
          <SaveRecordings
            destinations={st.exports}
            refresh={refreshState}
            items={selected}
            cameras={st.cameras}
            external={() => {
              review(false);
              external();
            }}
            close={() => review(false)}
            bytes={bytes}
            api={api}
          />
        </Modal>
      )}
      {calendar && (
        <RecordingCalendar
          cam={cam}
          kind={kind}
          day={day}
          choose={choose}
          close={() => showCalendar(false)}
        />
      )}
      {error && (
        <div className="hint amber" role="alert">
          {error}
        </div>
      )}
      {time && (
        <small className="search-status" role="status">
          {loading
            ? "Finding clips…"
            : "From " + time + " · recorder time · oldest first"}
          {!pages.length && !loading
            ? " · Includes up to two earlier clips"
            : ""}
        </small>
      )}
      {canExport && (!!rows.length || !!selected.length) && (
        <div
          className={"row archive-tools" + (selected.length ? " choosing" : "")}
        >
          <div className="inline">
            {rows.length > 0 && (
              <button className="ghost" onClick={() => toggle(rows)}>
                {all ? <SquareCheck /> : <Square />}
                {all ? "Deselect page" : "Select page"}
              </button>
            )}
            {rows.some(deletable) && rows.some((r) => !deletable(r)) && (
              <button
                className="ghost"
                onClick={() => toggle(rows.filter(deletable))}
              >
                {rows.filter(deletable).every((r) => marked.has(clipKey(r)))
                  ? "Deselect local"
                  : "Select local on page"}
              </button>
            )}
          </div>
          {!!selected.length && (
            <div className="inline">
              <button className="ghost" onClick={() => select([])}>
                Clear
              </button>
              {!!removable.length && (
                <button
                  className="delete-local"
                  disabled={removable.length > 96}
                  title="Only unprotected local copies · up to 96 at a time"
                  onClick={() => remove(removable)}
                >
                  <Trash2 />
                  Delete local ({removable.length})
                </button>
              )}
              <button className="primary" onClick={openImport}>
                <ArrowDownToLine />
                Import ({selected.length})
              </button>
            </div>
          )}
        </div>
      )}
      {!rows.length && !error && !loading && (
        <section className="empty">
          <Film />
          <h2>No recordings here</h2>
          {day ? (
            <button onClick={() => choose("")}>Show all dates</button>
          ) : (
            "Finished clips appear here once recording or import starts."
          )}
        </section>
      )}
      <div className="clips" aria-busy={loading}>
        {rows.map((r) => (
          <section
            key={r.id}
            className={marked.has(clipKey(r)) ? "selected-clip" : ""}
          >
            <button
              className="preview"
              aria-label={"Play " + stamp(r)}
              onClick={() => play({ ...r, continuous: true })}
            >
              <img
                loading="lazy"
                decoding="async"
                alt=""
                src={"/api/media/" + r.id + "/thumb"}
              />
              <span>
                <Play />
              </span>
            </button>
            <div className="row details">
              <div>
                <h3>{stamp(r)}</h3>
                <small>
                  {st.cameras.find((c) => c.id === r.cam)?.name} ·{" "}
                  {Math.round(r.seconds)}s ·{" "}
                  <span title={r.size.toLocaleString() + " bytes"}>
                    {bytes(r.size)}
                  </span>
                  {r.recovered
                    ? " · Recovered from SD"
                    : r.motion
                      ? " · Motion"
                      : ""}
                </small>
                <div className="clip-locations">
                  {!!r.local && (
                    <span>
                      <HardDrive />
                      {r.fallback ? "SSD fallback" : "Local"}
                    </span>
                  )}
                  {!!r.buffered && (
                    <span>
                      <Cpu />
                      RAM · pending
                    </span>
                  )}
                  {r.providers?.split(",").map((p) => (
                    <span key={p}>
                      <Cloud />
                      {providers[p]}
                    </span>
                  ))}
                  {!!r.local && !r.providers && r.backup === "retry" && (
                    <span className="amber">Upload retry</span>
                  )}
                </div>
              </div>
              <button
                title={r.pin ? "Unprotect" : "Protect from cleanup"}
                className={"icon " + (r.pin ? "active" : "")}
                onClick={() => save("pin/" + r.id, {}, refresh)}
              >
                <Pin />
              </button>
            </div>
            {canExport && (
              <div className="row clip-actions">
                <button
                  className="ghost"
                  aria-pressed={marked.has(clipKey(r))}
                  onClick={() => toggle([r])}
                >
                  {marked.has(clipKey(r)) ? <SquareCheck /> : <Square />}
                  {marked.has(clipKey(r)) ? "Selected" : "Select"}
                </button>
                {deletable(r) && (
                  <button
                    className="ghost delete-local"
                    disabled={!!selected.length}
                    onClick={() => remove([r])}
                  >
                    <Trash2 />
                    Delete local
                  </button>
                )}
              </div>
            )}
          </section>
        ))}
      </div>
      <div className="row">
        <button
          disabled={!pages.length}
          onClick={() => change(pages.slice(0, -2))}
        >
          <ChevronLeft />
          {time ? "Earlier" : "Newer"}
        </button>
        <button
          disabled={rows.length < 96}
          onClick={() => change([...pages, rows.at(-1).id, rows.at(-1).start])}
        >
          {time ? "Later" : "Older"}
          <ChevronRight />
        </button>
      </div>
    </>
  );
}
function Storage({ st, save, cloud, go, edit }) {
  const [cfg, set] = useState(() => {
      const s = st.settings;
      const accounts = {
        drive: st.clouds.drive.policy,
        mega: st.clouds.mega.policy,
      };
      return { ...s, accounts };
    }),
    [account, put] = useState({ user: "", password: "" });
  const f = form(cfg, set),
    a = form(account, put);
  const ram = st.buffer;
  const selectedRam = Math.max(ram.min, Math.min(ram.max, cfg.buffer_mb));
  const [p, providerTab] = useState(
    st.settings.provider === "none" ? "drive" : st.settings.provider,
  );
  const limit = form(cfg.accounts[p], (update) =>
    set((prev) => ({
      ...prev,
      accounts: { ...prev.accounts, [p]: update(prev.accounts[p]) },
    })),
  );
  const [busy, wait] = useState(false);
  const [personal, setPersonal] = useState(true);
  const [clientFile, setClientFile] = useState<File | null>(null);
  const [clientError, setClientError] = useState("");
  const [sizeError, setSizeError] = useState("");
  const sizeIssue = () => {
    for (const key of cloud ? ["drive", "mega"] : ["disk"]) {
      const local = key === "disk";
      const name = local ? "Local archive" : providers[key];
      const capacity = local ? cfg.local_gb : cfg.accounts[key].cloud_gb;
      const reserve = local ? cfg.reserve : cfg.accounts[key].cloud_reserve;
      if (
        !Number.isFinite(+capacity) ||
        +capacity < (local ? 1 : 0.5) ||
        +capacity > 100000
      )
        return (
          name +
          " needs a valid storage limit between " +
          (local ? 1 : 0.5) +
          " and 100000 GB."
        );
      if (
        reserve === "" ||
        !Number.isFinite(+reserve) ||
        +reserve < 0 ||
        +reserve >= +capacity ||
        +reserve > (local ? 10000 : 1000)
      )
        return (
          name +
          " needs a reserve of zero or more, smaller than the storage limit and at most " +
          (local ? 10000 : 1000) +
          " GB."
        );
    }
    return "";
  };
  const link = async () => {
    wait(true);
    setClientError("");
    try {
      let driveClient;
      if (p === "drive" && personal) {
        try {
          if (!clientFile || clientFile.size > 32768) throw Error();
          const { client_id, client_secret } = JSON.parse(
            await clientFile.text(),
          ).installed;
          if (
            typeof client_id !== "string" ||
            !client_id.endsWith(".apps.googleusercontent.com") ||
            typeof client_secret !== "string" ||
            !client_secret
          )
            throw Error();
          driveClient = { client_id, client_secret };
        } catch {
          setClientError(
            "Choose a valid Google Desktop app JSON file (up to 32 KB). Web and service account keys are unsupported.",
          );
          return;
        }
      }
      await save(
        "link",
        p === "drive"
          ? { provider: p, driveClient }
          : { ...account, provider: p },
        () => {
          put({ user: "", password: "" });
          setClientFile(null);
        },
        p === "drive"
          ? "Confirm with your master password, then complete Google sign-in in the recorder’s browser within three minutes."
          : undefined,
      );
    } finally {
      wait(false);
    }
  };
  return (
    <div className="split">
      <section className="panel">
        <h2>{cloud ? "Cloud destination" : "Local archive"}</h2>
        <form
          onWheelCapture={() => {
            const active = document.activeElement;
            if (active instanceof HTMLInputElement && active.type === "number")
              active.blur();
          }}
          onChange={() => setSizeError("")}
          onSubmit={(e) => {
            e.preventDefault();
            const issue = sizeIssue();
            if (issue) {
              setSizeError(issue);
              return;
            }
            const accounts = { ...cfg.accounts };
            for (const key of ["drive", "mega"]) {
              const policy = accounts[key];
              accounts[key] = {
                ...policy,
                cloud_gb: Number(policy.cloud_gb),
                cloud_reserve: Number(policy.cloud_reserve),
              };
            }
            if (
              (!cloud ||
                !["drive", "mega"].some(
                  (k) =>
                    cfg.accounts[k]?.purge &&
                    !(
                      st.settings.accounts[k]?.purge ??
                      (st.settings.provider === k && st.settings.purge)
                    ),
                ) ||
                confirm(
                  "Permanently delete eligible, unprotected TapoSync cloud clips as they expire or storage fills?",
                )) &&
              confirm(
                "Apply storage limits? Oldest unprotected clips can be removed when limits are reached.",
              )
            )
              save(
                "settings",
                cloud
                  ? { ...cfg, accounts, ...(accounts[cfg.provider] || {}) }
                  : {
                      ...st.settings,
                      archive: cfg.archive,
                      local_gb: Number(cfg.local_gb),
                      buffer_mb: selectedRam,
                      reserve: Number(cfg.reserve),
                    },
              );
          }}
        >
          {cloud ? (
            <>
              <h3>Camera assignments</h3>
              {f.select("provider", "Default destination", providers)}
              {st.cameras.map((c) => (
                <Field
                  name={
                    title(c) + (c.mode === "off" ? " · Local only mode" : "")
                  }
                  key={c.id}
                >
                  <select
                    value={cfg.routes[c.id] ?? ""}
                    onChange={(e) => {
                      const routes = { ...cfg.routes };
                      if (e.target.value) routes[c.id] = e.target.value;
                      else delete routes[c.id];
                      set({ ...cfg, routes });
                    }}
                  >
                    <option value="">
                      Use default · {providers[cfg.provider]}
                    </option>
                    {Object.keys(providers).map((k) => (
                      <option key={k} value={k}>
                        {providers[k]}
                      </option>
                    ))}
                  </select>
                  {c.route_since > 0 &&
                    (st.settings.routes[c.id] ?? st.settings.provider) !==
                      "none" && (
                      <small>
                        Current assignment starts {when(c.route_since)}
                      </small>
                    )}
                </Field>
              ))}
              <small>
                Choose the same account for shared backups or separate accounts
                for each camera. Local only mode overrides this assignment.
              </small>
              <div className="upload-control">
                <h3>Shared upload limits</h3>
                <div className="two">
                  {f.select("upload_workers", "Maximum uploads at once", {
                    1: "1 upload",
                    2: "2 uploads",
                  })}
                  <Field name="Combined upload limit (Mbps)">
                    <input
                      type="number"
                      min={1}
                      max={1000}
                      required
                      value={cfg.upload_mbps}
                      onChange={(e) => f.set("upload_mbps", +e.target.value)}
                    />
                  </Field>
                </div>
                {f.toggle(
                  "reduce_on_battery",
                  "Slow down on battery",
                  "Use one upload and longer pauses while unplugged. CPU and memory protection always apply.",
                )}
              </div>
              <h3>Account settings</h3>
              <Field name="Manage account">
                <select
                  value={p}
                  onChange={(e) => {
                    const id = e.target.value;
                    put({ user: "", password: "" });
                    setClientFile(null);
                    setClientError("");
                    providerTab(id);
                  }}
                >
                  {["drive", "mega"].map((k) => (
                    <option key={k} value={k}>
                      {providers[k]}
                    </option>
                  ))}
                </select>
              </Field>
              {p !== "none" && (
                <>
                  {!st.local ? (
                    <small>
                      Connect and manage accounts on the recorder laptop.
                    </small>
                  ) : !st.linked.includes(p) ? (
                    <>
                      {p === "mega" ? (
                        <div className="two">
                          {a.text("user", "MEGA email", "", "email")}
                          {a.text("password", "Password", "", "password")}
                        </div>
                      ) : (
                        <>
                          <Field name="Google sign-in">
                            <select
                              value={personal ? "personal" : "shared"}
                              onChange={(e) => {
                                setPersonal(e.target.value === "personal");
                                setClientFile(null);
                                setClientError("");
                              }}
                            >
                              <option value="personal">
                                Personal OAuth client
                              </option>
                              <option value="shared">
                                Shared rclone client
                              </option>
                            </select>
                          </Field>
                          {personal ? (
                            <>
                              <Field name="Desktop OAuth client JSON">
                                <input
                                  type="file"
                                  accept=".json,application/json"
                                  onChange={(e) => {
                                    setClientFile(e.target.files?.[0] ?? null);
                                    setClientError("");
                                  }}
                                />
                              </Field>
                              <small>
                                Create a Desktop app client in Google Cloud with
                                Drive API enabled. Windows protects the saved
                                credentials on this recorder. For continuous
                                backups, use a production OAuth audience.
                              </small>
                              {clientError && (
                                <div className="hint amber" role="alert">
                                  {clientError}
                                </div>
                              )}
                            </>
                          ) : (
                            <small>
                              Shared sign-in may hit Google’s rate limit. If you
                              see 403 rate_limit_exceeded, choose Personal OAuth
                              client.
                            </small>
                          )}
                        </>
                      )}
                      <button
                        type="button"
                        disabled={
                          busy || (p === "drive" && personal && !clientFile)
                        }
                        onClick={link}
                      >
                        <Link2 />
                        {busy ? "Checking account…" : "Connect " + providers[p]}
                      </button>
                    </>
                  ) : (
                    <div className="row">
                      <span className="inline green">
                        <Check />
                        Account linked
                      </span>
                      <button
                        type="button"
                        onClick={() => {
                          if (
                            confirm(
                              "Remove saved credentials and cloud tracking? Existing cloud files will stay in your account.",
                            )
                          )
                            save("unlink/" + p, {});
                        }}
                      >
                        Unlink
                      </button>
                    </div>
                  )}
                  <div className="upload-control">
                    {limit.toggle(
                      "adaptive",
                      "Adaptive uploads",
                      "Adjust the pace every minute. Newest footage goes first, whether on disk or in RAM.",
                    )}
                    {cfg.accounts[p].adaptive ? (
                      <>
                        {limit.select(
                          "profile",
                          "Upload profile",
                          uploadProfiles,
                        )}
                        <small>{profileHelp[cfg.accounts[p].profile]}</small>
                        {limit.toggle(
                          "learn",
                          "Remember learned speed",
                          "Reuse this provider’s successful pace after a restart.",
                        )}
                      </>
                    ) : (
                      <Field
                        name="Pause between operations (seconds)"
                        des="One upload at a time. Cooldowns and recorder protections still apply."
                      >
                        <input
                          min={0.5}
                          max={60}
                          step={0.5}
                          required
                          type="number"
                          value={cfg.accounts[p].manual_gap}
                          onChange={(e) =>
                            limit.set("manual_gap", +e.target.value)
                          }
                        />
                      </Field>
                    )}
                  </div>
                  <div className="two">
                    {limit.gigabytes("cloud_gb", "Cloud limit (GB)")}
                    {limit.gigabytes("cloud_reserve", "Reserve (GB)")}
                  </div>
                  <small>
                    Set the reserve to 0 to use all available space up to the
                    cloud limit.
                  </small>
                  {limit.toggle(
                    "purge",
                    "Automatic cloud cleanup",
                    "Permanently delete expired clips and make room for new footage by removing the oldest unprotected clips on this account, including footage from previously assigned cameras. Protected clips and unrelated files stay untouched.",
                  )}
                </>
              )}
              <small>
                Switching providers starts backups with clips recorded from the
                time you save. Earlier clips stay in their original locations,
                including older SD footage downloaded later. Normal retention
                and cleanup still apply.
              </small>
            </>
          ) : (
            <>
              {f.text("archive", "Recording folder on server")}
              <div className="ram-control">
                <div className="row">
                  <h3>RAM buffer</h3>
                  <b>{selectedRam} MB</b>
                </div>
                <small>
                  {(ram.available / 1024).toFixed(1)} GB available of{" "}
                  {(ram.total / 1024).toFixed(1)} GB · {ram.cameras} camera
                  {ram.cameras === 1 ? "" : "s"}
                </small>
                <input
                  type="range"
                  aria-label="RAM buffer in MB"
                  min={ram.min}
                  max={ram.max}
                  value={selectedRam}
                  step={32}
                  onChange={(e) => f.set("buffer_mb", +e.target.value)}
                />
                <div className="row">
                  <small>{ram.min} MB</small>
                  <small>{ram.max} MB</small>
                </div>
                <small>
                  Shared by all cameras. Memory is allocated as needed. At 75%
                  usage, pending uploads move to the SSD. The limit excludes
                  playback, encoding and upload tools.
                </small>
              </div>
              <div className="two">
                {f.gigabytes("local_gb", "Allocation (GB)")}
                {f.gigabytes("reserve", "Reserve (GB)")}
              </div>
              <small>
                0 GB disables the local reserve. Leave some free space if
                Windows shares the drive.
              </small>
              <div className="hint">
                <ShieldCheck />
                Choose an empty folder before first capture. The recorder checks
                the drive identity on reconnect and rotates the oldest
                unprotected clips first. Files awaiting backup are last to be
                removed under disk pressure.
              </div>
            </>
          )}
          {sizeError && (
            <small role="alert" className="amber">
              {sizeError}
            </small>
          )}
          <button className="primary">
            <Save />
            Save settings
          </button>
        </form>
      </section>
      <div className="stack">
        <Usage st={st} go={go} save={save} />
        <section className="panel">
          <h2>Camera policies</h2>
          {cloud &&
            Object.keys(st.clouds).map(
              (p) =>
                st.clouds[p].last > 0 && (
                  <small key={p}>
                    {providers[p]} · Last upload {when(st.clouds[p].last)}
                  </small>
                ),
            )}
          {st.cameras.map((c) => (
            <button key={c.id} className="policy" onClick={() => edit(c)}>
              <span>
                {title(c)}
                <small>
                  {cloud
                    ? providers[
                        c.mode === "off"
                          ? "none"
                          : (st.settings.routes[c.id] ?? st.settings.provider)
                      ] +
                      " · " +
                      modes[c.mode] +
                      " · "
                    : ""}
                  {recordingModes[c.storage_mode]} · {c.days} days
                  {cloud && c.mode === "hybrid"
                    ? " · " + c.recent + "h continuous"
                    : ""}
                </small>
              </span>
              <ChevronRight />
            </button>
          ))}
          <small>
            Hybrid keeps all recent footage, then prioritizes motion and
            adjacent clips. Storage limits may shorten either history.
          </small>
        </section>
      </div>
    </div>
  );
}
function StorageActivity({ cameras }) {
  const [period, choose] = useState("30");
  const [data, set] = useState(null);
  const [error, fail] = useState("");
  useEffect(() => {
    let active = true,
      timer;
    set(null);
    fail("");
    async function refresh() {
      try {
        const result = await api("storage-activity?period=" + period);
        if (active) {
          set(result);
          fail("");
        }
      } catch (e) {
        if (active) fail(e.message);
      } finally {
        if (active) timer = setTimeout(refresh, 30000);
      }
    }
    refresh();
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [period]);
  const gb = (n) =>
    n > 0 && n < 1e7 ? "<0.01 GB" : (n / 1e9).toFixed(2) + " GB";
  const fields = {
    captured: "Recorded / imported",
    downloaded: "SD downloads",
    ssd: "Saved to SSD",
    cloud: "Cloud uploads",
    sd_cloud: "SD to cloud",
  };
  const totals = {
    captured: 0,
    downloaded: 0,
    ssd: 0,
    drive: 0,
    mega: 0,
    sd_cloud: 0,
  };
  const rows = (data?.rows || []).map((r) => {
    for (const k of Object.keys(totals)) totals[k] += r[k];
    const camera = cameras.find((c) => c.id === r.cam);
    return {
      ...r,
      label: camera?.name || r.cam,
      color: camera?.color,
      cloud: r.drive + r.mega,
    };
  });
  const summary = {
    ...totals,
    cloud: totals.drive + totals.mega,
    label: "All cameras",
    source: "",
  };
  return (
    <section className="panel stack storage-statistics">
      <div className="row">
        <h2>Storage Statistics</h2>
        <select
          className="activity-period"
          aria-label="Storage Statistics period"
          value={period}
          onChange={(e) => choose(e.target.value)}
        >
          {Object.entries({
            "1": "1 day",
            "7": "7 days",
            "14": "14 days",
            "30": "30 days",
            "6m": "6 months",
            "1y": "1 year",
          }).map(([key, label]) => (
            <option value={key} key={key}>
              {label}
            </option>
          ))}
        </select>
      </div>
      {error && <small role="alert">{error}</small>}
      {data ? (
        <>
          <small>
            {data.start} – {data.end} · Recorder time · Tracking began{" "}
            {data.since}
          </small>
          {[summary, ...rows].map((r) => (
            <div
              key={r.cam + "-" + r.source}
              className={"activity-grid" + (r === summary ? " summary" : "")}
            >
              <div>
                <b>
                  {r.color && (
                    <i className="camera-dot" style={{ background: r.color }} />
                  )}{" "}
                  {r.label}
                </b>
                <small>
                  {r.source === "import"
                    ? "Manual import"
                    : sources[r.source] || "Total volume"}
                </small>
                {r !== summary && r.cloud > 0 && (
                  <small>
                    {[
                      r.drive > 0 && "Drive " + gb(r.drive),
                      r.mega > 0 && "MEGA " + gb(r.mega),
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </small>
                )}
              </div>
              {Object.entries(fields).map(([k, label]) => (
                <div key={k}>
                  <small>{label}</small>
                  <b>{gb(r[k])}</b>
                </div>
              ))}
            </div>
          ))}
          <div className="inline">
            <Cloud /> Google Drive · {gb(totals.drive)} &nbsp; MEGA ·{" "}
            {gb(totals.mega)}
          </div>
          <small>
            Completed video files, including SSD fallback and verified uploads,
            even after deletion. SD to cloud is part of cloud uploads. SD
            downloads include recovered RTSP gaps. Totals exclude temporary
            writes and network overhead.
          </small>
        </>
      ) : (
        !error && <small>Loading activity…</small>
      )}
    </section>
  );
}
function UpdatePanel({ save }) {
  const [info, set] = useState(null),
    [busy, wait] = useState(false),
    [error, fail] = useState("");
  async function check() {
    wait(true);
    fail("");
    try {
      set(await api("updates"));
    } catch (e) {
      fail(e.message);
      set(null);
    } finally {
      wait(false);
    }
  }
  useEffect(() => {
    if (!info?.running) return;
    const timer = setTimeout(check, 15000);
    return () => clearTimeout(timer);
  }, [info]);
  return (
    <section className="panel stack">
      <h2>Software updates</h2>
      <small>
        Check the public TapoSync main branch on GitHub. You can always use your
        existing update BAT.
      </small>
      {error && (
        <small className="amber" role="alert">
          {error}
        </small>
      )}
      {info?.running ? (
        <div role="status">
          Building and testing. The installer briefly stops recording and
          restarts TapoSync. Reopen the dashboard after restart.
        </div>
      ) : (
        <>
          {info && (
            <div role="status">
              Installed {info.current.slice(0, 8)} ·{" "}
              {info.ahead
                ? "Ahead of GitHub"
                : info.available
                  ? "GitHub has " + info.latest.slice(0, 8)
                  : "Up to date"}
            </div>
          )}
          <button disabled={busy} onClick={check}>
            {busy ? "Checking…" : "Check for updates"}
          </button>
          {info?.available &&
            (info.automatic ? (
              <button
                className="primary"
                disabled={busy}
                onClick={() =>
                  save(
                    "updates",
                    { revision: info.latest },
                    () => set({ running: true }),
                    "Build and install " +
                      info.latest.slice(0, 8) +
                      " from GitHub? Recording will briefly pause during installation and restart automatically.",
                  )
                }
              >
                Install update
              </button>
            ) : (
              <small>
                Automatic installation requires a clean local main checkout and
                installed desktop build. Use the update BAT.
              </small>
            ))}
        </>
      )}
    </section>
  );
}
function Host({ st, save }) {
  return (
    <div className="split">
      <section className="panel">
        <h2>Recorder</h2>
        {Object.entries({
          Status: "Running",
          Uptime: age(st.now - st.started),
          Archive: st.settings.archive,
          "Disk free": bytes(st.free),
          Application: "TapoSync 0.2.0",
        }).map(([k, v]) => (
          <div key={k} className="policy">
            <b>{k}</b>
            <span>{String(v)}</span>
          </div>
        ))}
      </section>
      <section className="panel stack">
        <h2>Private network</h2>
        <p>
          LAN access is disabled by default. Open Security to see active ports,
          review login attempts and manage approved browsers.
        </p>
      </section>
      {st.local && <UpdatePanel save={save} />}
      {st.local && <Backups st={st} api={api} Modal={Modal} />}
    </div>
  );
}
function RecorderClock({ wall, offline }) {
  // Advance the recorder's wall clock without converting it to the phone's zone.
  const [reading, tick] = useState({ wall, seconds: 0 });
  useEffect(() => {
    if (offline) return;
    const start = performance.now();
    const timer = setInterval(
      () =>
        tick({ wall, seconds: Math.floor((performance.now() - start) / 1000) }),
      1000,
    );
    return () => clearInterval(timer);
  }, [wall, offline]);
  const elapsed = reading.wall === wall ? reading.seconds : 0;
  const date = new Date(Date.parse(wall + "Z") + elapsed * 1000);
  return (
    <span
      className="date inline"
      title={offline ? "Last recorder time" : "Recorder time"}
    >
      <CalendarDays />
      <span>
        {date.toLocaleDateString("en-GB", {
          weekday: "short",
          day: "numeric",
          month: "short",
          year: "numeric",
          timeZone: "UTC",
        })}
      </span>
      <time>{date.toISOString().slice(11, 19)}</time>
    </span>
  );
}

function App({ lock }) {
  const [st, set] = useState(null),
    [page, view] = useState(0),
    [menu, toggle] = useState(false),
    [modal, edit] = useState(null),
    [clip, play] = useState(null);
  const [importing, setImport] = useState(false);
  const [selection, mark] = useState([]);
  const [imported, requery] = useState(0);
  const [msg, toast] = useState(""),
    [down, offline] = useState(false),
    [request, ask] = useState(null),
    [focus, select] = useState("");
  const [seen, read] = useState(Number(localStorage.lastSeen) || 0);
  const timer = useRef(null);
  const tell = (m) => {
    toast(m);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => toast(""), 5500);
  };
  const refresh = async () => {
    try {
      const data = await api("state");
      // Profiles created before the palette get distinct defaults without a migration.
      const colors = Object.values(palette);
      for (const [index, camera] of data.cameras.entries()) {
        if (camera.color) continue;
        const preferred = colors[index % colors.length];
        camera.color = data.cameras.some((c) => c.color === preferred)
          ? nextColor(data.cameras)
          : preferred;
      }
      set(data);
      offline(false);
    } catch (e) {
      if (e.message === "Sign in again.") lock();
      else offline(true);
    }
  };
  useEffect(() => {
    refresh();
    let t = setInterval(refresh, 4000);
    return () => clearInterval(t);
  }, []);
  useAutoLock(api, st?.idle, lock);
  const signOut = () => {
    lock();
    api("logout", {}).catch(() => {});
  };
  const save = async (url, data, done?, message?) => {
    if (
      !st.local &&
      !url.startsWith("pin/") &&
      url !== "security/password" &&
      url !== "schedules"
    ) {
      tell("Open this setting on the recorder laptop.");
      return;
    }
    const confirmed = await new Promise((resolve) =>
      ask({ url, data, message, resolve }),
    );
    if (confirmed) {
      await refresh();
      done?.();
    }
  };
  const closeRequest = (ok) => {
    request.resolve(ok);
    ask(null);
  };
  const go = (i) => {
    view(i);
    toggle(false);
    window.scrollTo(0, 0);
    if (i === 6) {
      const last = st.events[0]?.id || 0;
      localStorage.lastSeen = last;
      read(last);
    }
  };
  const message = msg && <div className="toast">{msg}</div>;
  if (!st)
    return (
      <div className="empty">
        {down ? "Recorder unavailable. Retrying…" : "Connecting to TapoSync…"}
      </div>
    );
  const cs = st.cameras,
    c =
      cs.find((c) => c.id === focus) ||
      cs.find((c) => c.source !== "live") ||
      cs[0];
  const add = (
    <button
      className="primary"
      onClick={() => edit({ ...modelDefaults, color: nextColor(cs) })}
    >
      <Plus />
      Add camera
    </button>
  );
  const online = cs.filter((c) => c.status === "Recording").length;
  const rtsp = cs.filter((c) => c.source === "live");
  return (
    <>
      <aside className={menu ? "open" : ""}>
        <button
          className="brand brand-lock"
          onClick={signOut}
          title="Lock dashboard"
          aria-label="TapoSync · Lock dashboard"
        >
          <img src="/icon.svg" />
          TapoSync
          <Lock />
        </button>
        {[0, 1, 2, 10, 9, 3, 4, 5, 6, 7, 8].map((i) => {
          const [label, Icon] = nav[i];
          return (
            <div key={label}>
              {(i === 0 || i === 4) && (
                <div className="group">{i ? "System" : "Workspace"}</div>
              )}
              <button
                onClick={() => go(i)}
                className={"nav " + (page === i ? "active" : "")}
              >
                <Icon />
                {label}
                {i === 1 && <span className="count">{cs.length}</span>}
              </button>
            </div>
          );
        })}
        <div className="spacer" />
        <button className="server" onClick={() => go(7)}>
          <div className="servericon">
            <Cpu />
            <i />
          </div>
          <span>
            Windows host
            <small>
              {down ? "Disconnected" : "Running · " + age(st.now - st.started)}
            </small>
          </span>
          <ChevronRight />
        </button>
      </aside>
      {menu && <div className="scrim" onClick={() => toggle(false)} />}
      <main>
        <div className="top row">
          <button className="icon mobile" onClick={() => toggle(true)}>
            <Menu />
          </button>
          <span className="inline">
            <i className={"status " + (down ? "warn" : "")} />
            {down ? "Host disconnected" : "Recorder running"}
          </span>
          <div className="inline">
            <button
              className="ghost lockNow"
              onClick={signOut}
              aria-label="Lock dashboard"
            >
              <Lock />
              Lock
            </button>
            <RecorderClock wall={st.recorderTime} offline={down} />
            <button
              className="icon bell"
              title="Activity log"
              onClick={() => go(6)}
            >
              <Bell />
              {st.events.some((e) => e.id > seen && e.kind === "warning") && (
                <i />
              )}
            </button>
          </div>
        </div>
        <div className="content">
          {page === 10 && <Weekly cameras={cs} api={api} save={save} />}
          {page !== 2 && page !== 10 && (
            <div className="row heading">
              <div>
                <h1>{nav[page][0]}</h1>
                <p>
                  {
                    [
                      cs.length +
                        " cameras · " +
                        online +
                        " recording · " +
                        cs.reduce((s, c) => s + c.total, 0).toLocaleString() +
                        " local clips",
                      "Configure sources, audio and retention.",
                      "Browse recordings by date and manage local copies.",
                      "Set the hourly transfer limit for each camera.",
                      "Assign each camera to a linked account and manage storage limits.",
                      "Manage recording space on this Windows host.",
                      "Recent connectivity, recording and storage events.",
                      "Recorder health and storage.",
                      "Manage sign-in, trusted browsers and recording privacy.",
                      "Manage SD gap recovery, automatic downloads and manual imports.",
                    ][page]
                  }
                </p>
              </div>
              {page < 2 && add}
            </div>
          )}
          {st.free < 0 && (
            <div className="hint amber">
              <CircleAlert />
              Archive unavailable. Reconnect the original recording drive.
            </div>
          )}
          {page < 2 &&
            rtsp.length >= 7 &&
            rtsp.some((c) => c.recording_engine === "nut") && (
              <div className="hint">
                <CircleAlert />
                With {rtsp.length} RTSP cameras, consider Direct MP4 in Cameras
                to reduce temporary writes and conversion work.
              </div>
            )}
          {page < 2 && (
            <div className="two cards">
              {cs.map((c) => (
                <Card
                  key={c.id}
                  c={c}
                  edit={edit}
                  play={play}
                  overview={page === 0}
                  pair={st.local ? () => go(9) : null}
                />
              ))}
            </div>
          )}
          {page === 0 && (
            <>
              <div className="split">
                <div className="overview-panels">
                  <StorageActivity cameras={cs} />
                  <section className="panel chart">
                    <div className="row">
                      <h2>Bandwidth schedule</h2>
                      <button className="ghost" onClick={() => go(3)}>
                        {c.name}
                        <ArrowUpRight />
                      </button>
                    </div>
                    <Graph camera={c} save={save} compact />
                    <small className="caption">
                      {c.source === "folder"
                        ? "Export folder · " + c.status
                        : c.recovery
                          ? "SD gap recovery · " + c.recovery.status
                          : c.automatic
                            ? "Remote Tapo · " + c.status
                            : "Enable automatic downloads or an export folder first"}
                    </small>
                  </section>
                </div>
                <Usage st={st} go={go} save={save} />
              </div>
              <section className="panel">
                <div className="row">
                  <h2>Recent activity</h2>
                  <button className="ghost" onClick={() => go(6)}>
                    View log <ChevronRight />
                  </button>
                </div>
                <Events st={st} short />
              </section>
            </>
          )}
          {page === 1 && !!rtsp.length && (
            <section className="panel stack">
              <h2>RTSP recording engines</h2>
              <small>
                Engine changes apply at the next clip boundary.{" "}
                {st.local
                  ? "Apply each camera separately."
                  : "Make changes on the recorder."}
              </small>
              <div className="two">
                {rtsp.map((camera) => (
                  <EngineRow
                    key={[
                      camera.id,
                      camera.recording_engine,
                      camera.engine_fallback,
                    ].join("-")}
                    camera={camera}
                    save={save}
                    local={st.local}
                  />
                ))}
              </div>
            </section>
          )}
          {page === 1 && (
            <section className="panel">
              <h2>Sources</h2>
              {cs.map((c) => (
                <div className="policy" key={c.id}>
                  <span>
                    {title(c)}
                    <small>
                      {c.last
                        ? "Last source contact · " + when(c.last)
                        : "No source contact yet"}
                    </small>
                    <small>
                      {c.oldest
                        ? "Oldest local clip · " + when(c.oldest)
                        : "No local history"}
                    </small>
                  </span>
                  <span>
                    {c.total} clips · {bytes(c.size)}
                  </span>
                </div>
              ))}
              {note}
            </section>
          )}
          {importing && (
            <ImportEvent
              cameras={cs}
              close={() => setImport(false)}
              done={() => {
                setImport(false);
                requery((n) => n + 1);
                refresh();
                tell("Event imported");
              }}
            />
          )}
          {page === 2 && (
            <Archive
              st={st}
              down={down}
              refreshState={refresh}
              save={save}
              play={play}
              selected={selection}
              select={mark}
              imported={imported}
              external={() => setImport(true)}
              tell={tell}
            />
          )}
          {page === 3 && (
            <section className="panel chart expanded">
              <div className="row">
                <h2>Download limits</h2>
                <select
                  aria-label="Camera"
                  value={c.id}
                  onChange={(e) => select(e.target.value)}
                >
                  {cs.map((c) => (
                    <option value={c.id} key={c.id}>
                      {title(c)}
                    </option>
                  ))}
                </select>
              </div>
              <Graph key={c.id} camera={c} save={save} />
              <div className="policy">
                <span>
                  {c.status} · {bytes(c.daily)} in the last 24h
                </span>
                <span>
                  {c.speed || 0} kbps · {c.queue || 0} queued
                </span>
              </div>
              {c.source === "direct" && note}
            </section>
          )}
          {(page === 4 || page === 5) && (
            <Storage
              key={page}
              st={st}
              go={go}
              save={save}
              cloud={page === 4}
              edit={edit}
            />
          )}
          {page === 6 && (
            <section className="panel">
              <Events st={st} />
            </section>
          )}
          {page === 7 && <Host st={st} save={save} />}
          {page === 9 && (
            <Remote
              api={api}
              save={save}
              st={st}
              play={play}
              go={go}
              select={select}
              refresh={refresh}
            />
          )}
          {page === 8 && <Security api={api} save={save} lock={signOut} />}
        </div>
      </main>
      {modal && (
        <CameraForm
          camera={modal}
          close={() => edit(null)}
          save={save}
          st={st}
        />
      )}
      {clip?.live && (
        <Modal name={"Live view · " + clip.name} onClose={() => play(null)}>
          <LiveView id={clip.live} remote={clip.remote} />
        </Modal>
      )}
      {clip && !clip.live && (
        <Modal name="Playback" onClose={() => play(null)}>
          <RecordingPlayer key={clip.id} clip={clip} cameras={cs} />
        </Modal>
      )}
      {request && (
        <Confirm
          request={request}
          close={closeRequest}
          api={api}
          tell={tell}
          lock={lock}
        />
      )}
      {message}
    </>
  );
}
createRoot(document.getElementById("root")!).render(
  <Gate Dashboard={App} api={api} />,
);
