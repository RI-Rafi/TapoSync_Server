import { useEffect, useRef, useState } from "react";
import {
  CalendarPlus,
  Check,
  RefreshCw,
  RotateCcw,
  Save,
  Trash2,
  X,
} from "lucide-react";
import "./weekly.css";

const days = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const times = Array.from(
  { length: 49 },
  (_, i) =>
    String(Math.floor(i / 2)).padStart(2, "0") + (i % 2 ? ":30" : ":00"),
);
const initial = { enabled: false, profile: "always", slots: "1".repeat(336) };

function WeekGrid({ slots, paint, remote }) {
  const drag = useRef(null);
  const viewport = useRef(null);
  const [cursor, setCursor] = useState(0);
  const [hover, show] = useState(null);
  const range = (i) =>
    days[Math.floor(i / 48)] + " " + times[i % 48] + "–" + times[(i % 48) + 1];
  function start(e, i) {
    if (!e.isPrimary || e.button !== 0 || drag.current) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    const value = slots[i] === "1" ? "0" : "1";
    drag.current = { pointer: e.pointerId, i, value };
    setCursor(i);
    show(i);
    paint([i], value);
  }
  function move(e) {
    const d = drag.current;
    if (!d || d.pointer !== e.pointerId) return;
    const tile = document
      .elementFromPoint(e.clientX, e.clientY)
      ?.closest("[data-slot]");
    if (!tile || !e.currentTarget.contains(tile)) return;
    const i = Number(tile.getAttribute("data-slot"));
    if (i === d.i) return;
    // Fill skipped tiles on fast swipes. Reversing direction keeps the brush
    // chosen by the first tile, even across a mixture of on and off times.
    const x = Math.floor(d.i / 48),
      y = d.i % 48;
    const dx = Math.floor(i / 48) - x,
      dy = (i % 48) - y;
    const steps = Math.max(Math.abs(dx), Math.abs(dy));
    const path = Array.from(
      { length: steps },
      (_, n) =>
        Math.round(x + (dx * (n + 1)) / steps) * 48 +
        Math.round(y + (dy * (n + 1)) / steps),
    );
    paint(path, d.value);
    d.i = i;
    show(i);
  }
  function end(e) {
    if (drag.current?.pointer === e.pointerId) drag.current = null;
  }
  function key(e, i) {
    const delta = { ArrowDown: 1, ArrowUp: -1, ArrowRight: 48, ArrowLeft: -48 }[
      e.key
    ];
    if (!delta) return;
    e.preventDefault();
    const to = i + delta;
    if (
      to < 0 ||
      to >= 336 ||
      (Math.abs(delta) === 1 && Math.floor(i / 48) !== Math.floor(to / 48))
    )
      return;
    setCursor(to);
    viewport.current.querySelector('[data-slot="' + to + '"]').focus();
  }
  return (
    <>
      <div className="week-legend">
        <span>
          <i />
          {remote ? "Download" : "Continuous recording"}
        </span>
        <span>
          <i />
          {remote ? "No download" : "No recording"}
        </span>
        <output>
          {hover === null
            ? slots.replaceAll("0", "").length / 2 + " h / week"
            : range(hover)}
        </output>
      </div>
      <div className="week-scroll" ref={viewport}>
        <div className="week-line week-days">
          <span>Time</span>
          {days.map((d) => (
            <b key={d}>{d}</b>
          ))}
        </div>
        <div
          className="week-matrix"
          onPointerMove={move}
          onLostPointerCapture={end}
          onPointerUp={end}
          onPointerCancel={end}
          onPointerLeave={() => show(null)}
        >
          {times.slice(0, 48).map((t, row) => (
            <div className="week-line" key={t}>
              <span>{t}</span>
              {days.map((day, col) => {
                const i = col * 48 + row;
                return (
                  <button
                    key={day}
                    data-slot={i}
                    aria-label={range(i)}
                    aria-pressed={slots[i] === "1"}
                    tabIndex={cursor === i ? 0 : -1}
                    onFocus={() => {
                      setCursor(i);
                      show(i);
                    }}
                    onPointerEnter={() => {
                      if (!drag.current) show(i);
                    }}
                    onPointerDown={(e) => start(e, i)}
                    onKeyDown={(e) => key(e, i)}
                    onClick={(e) => {
                      if (e.detail === 0)
                        paint([i], slots[i] === "1" ? "0" : "1");
                    }}
                  />
                );
              })}
            </div>
          ))}
        </div>
        <div className="week-end">24:00</div>
      </div>
      <div className="week-jump">
        {[0, 12, 24, 36].map((row) => (
          <button
            key={row}
            className="ghost"
            onClick={() => {
              const area = viewport.current;
              area.scrollTop =
                area.querySelector('[data-slot="' + row + '"]').offsetTop -
                area.firstChild.offsetHeight;
            }}
          >
            {times[row]}
          </button>
        ))}
      </div>
    </>
  );
}

export default function Weekly({ cameras, api, save }) {
  const [book, setBook] = useState(null);
  const [error, fail] = useState("");
  const [selected, pick] = useState("");
  const [draft, edit] = useState(null);
  const [name, rename] = useState<string | null>(null);
  const [busy, wait] = useState(false);
  const available = cameras.filter(
    (c) => c.source === "live" || c.source === "direct",
  );
  const camera = available.find((c) => c.id === selected) || available[0];
  const reset = () => {
    edit(null);
    rename(null);
  };
  async function reload() {
    wait(true);
    try {
      const next = await api("schedules");
      setBook(next);
      reset();
      fail("");
    } catch (e) {
      fail(e.message);
    } finally {
      wait(false);
    }
  }
  useEffect(() => {
    reload();
  }, []);
  useEffect(() => {
    reset();
  }, [camera?.id, camera?.source]);
  if (!camera)
    return (
      <section className="panel">
        <h1>Recording Schedule</h1>
        <p>Add a Local RTSP or Remote Tapo camera to set a schedule.</p>
      </section>
    );
  if (!book)
    return (
      <section className="panel">
        {error || "Loading schedules…"}{" "}
        {error && <button onClick={reload}>Retry</button>}
      </section>
    );
  const original = book.rules[camera.id] || initial;
  const rule = draft || original;
  const remote = camera.source === "direct";
  const profiles = book.profiles;
  const creating = name !== null;
  const dirty =
    creating ||
    rule.slots !== original.slots ||
    rule.enabled !== original.enabled ||
    rule.profile !== original.profile;
  const discard = () => !dirty || confirm("Discard unsaved schedule changes?");
  function paint(path, value) {
    edit((previous) => {
      const base = previous || original;
      const bits = base.slots.split("");
      for (const i of path) bits[i] = value;
      return { ...base, slots: bits.join(""), profile: "" };
    });
  }
  function commit(remove = false) {
    const action = remove ? "delete" : creating ? "create" : "apply";
    const what = remote ? "download" : "live recording";
    const message = remove
      ? "Delete “" +
        profiles[rule.profile].name +
        "”? Cameras keep their current times as custom schedules. Enter your master password to confirm."
      : (creating ? "Save “" + name.trim() + "” and " : "") +
        (rule.enabled
          ? "apply the " + what + " schedule to "
          : "disable scheduling for ") +
        camera.name +
        (!rule.enabled
          ? ". All times will be allowed."
          : rule.slots.includes("1")
            ? "."
            : ". All times will be blocked.") +
        " Confirm with your master password.";
    save(
      "schedules",
      {
        version: book.version,
        action,
        camera: camera.id,
        source: camera.source,
        ...rule,
        name: name?.trim() || "",
      },
      reload,
      message.charAt(0).toUpperCase() + message.slice(1),
    );
  }
  const ready = remote ? camera.automatic : camera.enabled;
  return (
    <div className="weekly">
      <div className="row week-title">
        <div>
          <h1>{remote ? "Download Schedule" : "Live Recording Schedule"}</h1>
          <p>
            {remote
              ? "Choose footage by its original time on the camera. Bandwidth controls when it transfers."
              : "Choose when the recorder captures this RTSP stream. SD recovery skips scheduled breaks."}
          </p>
        </div>
        <button onClick={() => rename("")} disabled={creating || busy}>
          <CalendarPlus />
          New profile
        </button>
      </div>
      <div className="week-controls">
        <section className="panel">
          <div className="row week-toggle">
            <label>
              <input
                type="checkbox"
                role="switch"
                checked={rule.enabled}
                onChange={(e) => edit({ ...rule, enabled: e.target.checked })}
              />
              Enable scheduling
            </label>
            <button
              className="ghost"
              onClick={() => {
                if (discard()) reload();
              }}
              disabled={busy}
              title="Reload saved schedules"
            >
              <RefreshCw />
              Reload
            </button>
          </div>
          <div className="week-options">
            <label>
              Camera
              <select
                value={camera.id}
                onChange={(e) => {
                  if (discard()) {
                    reset();
                    pick(e.target.value);
                  }
                }}
              >
                {available.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.name} · {c.model} ·{" "}
                    {c.source === "live" ? "Local RTSP" : "Remote Tapo"}
                  </option>
                ))}
              </select>
            </label>
            {creating ? (
              <div className="week-profile">
                <label>
                  New profile name
                  <input
                    autoFocus
                    placeholder="e.g. Weekday nights"
                    maxLength={48}
                    value={name}
                    onChange={(e) => rename(e.target.value)}
                  />
                </label>
                <button
                  aria-label="Cancel new profile"
                  onClick={() => rename(null)}
                >
                  <X />
                </button>
              </div>
            ) : (
              <div className="week-profile">
                <label>
                  Schedule profile
                  <select
                    value={rule.profile}
                    onChange={(e) => {
                      const profile = e.target.value;
                      edit({
                        ...rule,
                        profile,
                        slots: profiles[profile].slots,
                      });
                    }}
                  >
                    {!rule.profile && (
                      <option value="" disabled>
                        Custom schedule
                      </option>
                    )}
                    {Object.keys(profiles).map((id) => (
                      <option key={id} value={id}>
                        {profiles[id].name}
                      </option>
                    ))}
                  </select>
                </label>
                <button
                  aria-label="Delete profile"
                  title="Delete profile"
                  disabled={!rule.profile || rule.profile === "always" || busy}
                  onClick={() => commit(true)}
                >
                  <Trash2 />
                </button>
              </div>
            )}
          </div>
          <small>
            {!rule.enabled
              ? "Scheduling is off. All times are allowed until you enable and save. "
              : remote
                ? "Selected times repeat each week in camera time. "
                : "Selected times repeat each week in recorder time. "}
            {!ready &&
              (remote
                ? "Enable automatic downloads in Remote Tapo for unattended transfers."
                : "Recording is disabled in Cameras.")}
          </small>
          {creating && (
            <small>
              Edit the tiles below to save a reusable copy. Other cameras keep
              their current times.
            </small>
          )}
          {error && <p role="alert">{error}</p>}
        </section>
        <div className="week-actions">
          <small>{dirty ? "Unsaved changes" : "Saved"}</small>
          <button className="ghost" disabled={!dirty || busy} onClick={reset}>
            <RotateCcw />
            Discard
          </button>
          <button
            className="primary"
            disabled={busy || !dirty || (creating && !name.trim())}
            onClick={() => commit()}
          >
            <Save />
            {creating ? "Save profile" : "Save schedule"}
          </button>
        </div>
      </div>
      <section className="panel week-editor">
        <div className="row week-tools">
          <div>
            <h2>Weekly timetable</h2>
            <small>
              Tap a tile or drag to paint. Each tile covers 30 minutes.
            </small>
          </div>
          <div className="inline">
            <button
              onClick={() =>
                edit({ ...rule, slots: initial.slots, profile: "always" })
              }
            >
              <Check />
              Select all
            </button>
            <button
              onClick={() =>
                edit({ ...rule, slots: "0".repeat(336), profile: "" })
              }
            >
              Clear all
            </button>
          </div>
        </div>
        <WeekGrid
          key={camera.id}
          slots={rule.slots}
          paint={paint}
          remote={remote}
        />
        <small className="week-touch">
          Swipe the time labels to scroll, or use the time shortcuts.
        </small>
      </section>
    </div>
  );
}
