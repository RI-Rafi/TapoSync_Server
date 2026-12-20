import { useState, useEffect } from "react";
import {
  ShieldCheck,
  HardDriveDownload,
  Globe2,
  ArrowRight,
  Play,
  RefreshCw,
  Lock,
  CheckCircle2,
  AlertTriangle,
  LogOut,
  CalendarDays,
} from "lucide-react";
import "./remote.css";

const dateLabel = (day: string) =>
  [day.slice(0, 4), day.slice(4, 6), day.slice(6)].join("-");
const model = (d) =>
  d.model.toUpperCase().match(/C\d{3}/)?.[0] || d.model.toUpperCase();

export default function Remote({ api, save, st, play, go, refresh }) {
  const [v, set] = useState<any>(null),
    [busy, wait] = useState(""),
    [error, fail] = useState("");
  const [dest, target] = useState(""),
    [index, choose] = useState(-1),
    [progress, report] = useState(null);
  const read = () =>
    api("remote")
      .then(set)
      .catch((e) => fail(e.message));
  useEffect(() => {
    if (st.local) read();
  }, [st.local]);
  useEffect(() => {
    if (busy !== "download" && !v?.progress) return;
    let live = true;
    const timer = setInterval(async () => {
      try {
        const latest = await api("remote");
        if (!live) return;
        report(latest.progress);
        if (!busy && !latest.progress) set(latest);
      } catch {}
    }, 1000);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [busy, v?.progress]);
  if (!st.local)
    return (
      <div className="hint">
        <Lock />
        Open the dashboard on the recorder laptop to access Remote Tapo.
      </div>
    );
  const locked = !!busy || !!v?.progress;
  async function run(action: string, data: any = {}) {
    if (locked) return;
    wait(action);
    fail("");
    report(null);
    try {
      const next = await api("remote/" + action, data);
      set(next);
      if (action === "download") refresh();
      else choose(-1);
      if (["dates", "disconnect"].includes(action)) target("");
    } catch (e) {
      fail(e.message);
      await read();
    } finally {
      wait("");
      report(null);
    }
  }
  function login(e) {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const input = e.currentTarget.querySelector("input[type=password]");
    input.value = "";
    if (v.step === "mfa") run("verify", { code: f.get("code") });
    else
      run("login", {
        email: f.get("email"),
        password: f.get("password"),
        method: Number(f.get("method")),
      });
  }
  const off = v?.step === "off",
    auth = ["login", "mfa"].includes(v?.step);
  const selected = v?.devices?.[v.camera];
  const options = st.cameras.filter(
    (c) => c.source === "direct" && selected && model(c) === model(selected),
  );
  const destination =
    options.find((c) => c.id === dest) ||
    (options.length === 1 ? options[0] : null);
  const clip = v?.clips?.[index];
  const reason = (c) =>
    c.start + c.duration > st.now
      ? "In progress"
      : c.duration > 300
        ? "Over 5 min"
        : destination && c.start < st.now - destination.days * 86400
          ? "Expired"
          : "";
  const transfer = progress || v?.progress;
  return (
    <div className="remote">
      {error && (
        <div role="alert" className="hint amber">
          <AlertTriangle />
          {error}
        </div>
      )}
      {!v && (
        <button onClick={read}>
          <RefreshCw />
          Refresh session
        </button>
      )}
      {v && (
        <section className="panel">
          <div className="row">
            <h2 className="inline">
              <Globe2 />
              {off
                ? "Connect to Tapo"
                : auth
                  ? "TP-Link ID"
                  : "Connected cameras"}
            </h2>
            {off ? (
              <small>Experimental</small>
            ) : (
              <button disabled={locked} onClick={() => run("disconnect")}>
                <LogOut />
                Disconnect
              </button>
            )}
          </div>
          {off && (
            <>
              <p>
                Use your Tapo account to find recordings without opening a
                camera port. This unofficial integration uses Topo and contacts
                TP-Link only after you sign in.
              </p>
              <div className="hint">
                <ShieldCheck />
                Only this local dashboard session can access the connection.
                Signing out or restarting clears it. TapoSync does not save your
                TP-Link password.
              </div>
              <button
                className="primary"
                onClick={() =>
                  save(
                    "remote/enable",
                    {},
                    read,
                    "Enable Remote Tapo for this local session with your TapoSync master password.",
                  )
                }
              >
                Enable for this session <ArrowRight />
              </button>
            </>
          )}
          {auth && (
            <form key={v.step} onSubmit={login} autoComplete="off">
              {v.step === "mfa" ? (
                <>
                  <p>
                    Enter the code sent to{" "}
                    {v.method === 1 ? "the Tapo app" : "your email"}. To request
                    a new code, disconnect and start again.
                  </p>
                  <label>
                    Verification code
                    <input
                      type="password"
                      inputMode="numeric"
                      name="code"
                      autoComplete="one-time-code"
                      required
                      maxLength={32}
                    />
                  </label>
                </>
              ) : (
                <>
                  <p>Use the same account as the Tapo mobile app.</p>
                  <div className="two">
                    <label>
                      TP-Link email
                      <input
                        type="email"
                        name="email"
                        required
                        autoComplete="off"
                        maxLength={320}
                      />
                    </label>
                    <label>
                      TP-Link password
                      <input
                        type="password"
                        name="password"
                        required
                        autoComplete="off"
                        maxLength={1024}
                      />
                    </label>
                  </div>
                  <label>
                    Preferred verification method
                    <select name="method">
                      <option value="2">Email code</option>
                      <option value="1">Tapo app code</option>
                    </select>
                  </label>
                </>
              )}
              <button disabled={locked} className="primary">
                {busy
                  ? "Connecting…"
                  : v.step === "mfa"
                    ? "Verify code"
                    : "Sign in"}
              </button>
            </form>
          )}
          {v.devices && (
            <>
              <p>
                Choose a camera to read recent recording dates. Close other Tapo
                playback sessions before downloading.
              </p>
              <div className="remoteCameras">
                {v.devices.map((d, i) => (
                  <button
                    key={i}
                    disabled={locked}
                    className={i === v.camera ? "chosen" : ""}
                    onClick={() => run("dates", { index: i })}
                  >
                    <CalendarDays />
                    <span>
                      {d.model}
                      <small>{d.alias || "Camera " + (i + 1)}</small>
                    </span>
                    {i === v.camera ? <RefreshCw /> : <ArrowRight />}
                  </button>
                ))}
              </div>
              {!v.devices.length && (
                <p>No cameras returned. Check the owner account in Tapo.</p>
              )}
              {busy === "dates" && <small>Reading SD card dates…</small>}
            </>
          )}
        </section>
      )}
      {selected && (
        <section className="panel">
          <h2>SD card · {selected.model}</h2>
          {v.dates.length === 0 ? (
            <p>
              No recent dates returned. Check the camera’s power, SD card and
              recording schedule.
            </p>
          ) : (
            <>
              <div className="two">
                <label>
                  Camera date · {v.zone}
                  <select
                    value={v.day || ""}
                    disabled={locked}
                    onChange={(e) => run("day", { day: e.target.value })}
                  >
                    <option value="" disabled>
                      Select a date
                    </option>
                    {v.dates.map((d) => (
                      <option key={d} value={d}>
                        {dateLabel(d)}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Save to
                  <select
                    disabled={locked || !options.length}
                    value={destination?.id || ""}
                    onChange={(e) => target(e.target.value)}
                  >
                    <option value="" disabled>
                      Choose an archive camera
                    </option>
                    {options.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.name} · {c.model}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              {!options.length ? (
                <div className="hint">
                  <AlertTriangle />
                  Add a camera with the matching model and Remote Tapo source.
                  Keep existing live cameras unchanged.
                  <button onClick={() => go(1)}>Cameras</button>
                </div>
              ) : (
                destination && (
                  <small>
                    {destination.days} day retention · Audio{" "}
                    {destination.audio ? "on" : "off"} ·{" "}
                    {destination.mode === "off" ||
                    st.settings.provider === "none"
                      ? "Local only"
                      : "Eligible for " +
                        (st.settings.provider === "drive"
                          ? "Google Drive"
                          : "MEGA") +
                        " backup"}
                  </small>
                )
              )}
              {busy === "day" && <small>Reading recordings…</small>}
              {v.clips && (
                <>
                  <div className="row">
                    <strong>{v.clips.length} recordings</strong>
                    <button
                      className="ghost"
                      disabled={locked}
                      onClick={() => run("day", { day: v.day })}
                    >
                      <RefreshCw />
                      Refresh
                    </button>
                  </div>
                  <div className="remoteList">
                    {v.clips.map((c, i) => (
                      <button
                        key={i}
                        disabled={locked || !!reason(c)}
                        aria-pressed={index === i}
                        className={index === i ? "chosen" : ""}
                        onClick={() => choose(i)}
                      >
                        <span>{c.time}</span>
                        <span>
                          {Math.floor(c.duration / 60)}m {c.duration % 60}s
                        </span>
                        <span>
                          {reason(c) || (index === i ? "Selected" : "Select")}
                        </span>
                      </button>
                    ))}
                  </div>
                  {busy === "download" || transfer ? (
                    <div role="status">
                      <progress value={transfer?.percent || 1} max="100" />
                      <div className="row">
                        <small>
                          {transfer?.text || "Requesting playback…"}
                        </small>
                        <button
                          disabled={transfer?.percent >= 99}
                          onClick={() =>
                            api("remote/cancel", {}).catch((e) =>
                              fail(e.message),
                            )
                          }
                        >
                          Cancel
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <small>
                        One completed clip up to five minutes. Manual transfers
                        use the available speed. The original remains on the
                        camera.
                      </small>
                      <button
                        className="primary"
                        disabled={
                          locked || !destination || !clip || !!reason(clip)
                        }
                        onClick={() =>
                          run("download", {
                            destination: destination.id,
                            index,
                            batch: v.batch,
                          })
                        }
                      >
                        <HardDriveDownload />
                        Download to Recordings
                      </button>
                    </>
                  )}
                  {v.saved && (
                    <div className="hint" role="status">
                      <CheckCircle2 />
                      <span>
                        Last import · {v.saved.seconds}s · {v.saved.resolution}{" "}
                        · {v.saved.mbps} Mbps
                        <br />
                        {v.saved.audio
                          ? "Audio verified"
                          : "Audio disabled, missing or incomplete"}
                      </span>
                      <button onClick={() => play(v.saved)}>
                        <Play />
                        Play
                      </button>
                    </div>
                  )}
                </>
              )}
            </>
          )}
        </section>
      )}
    </div>
  );
}
