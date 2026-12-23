import { useEffect, useRef, useState } from "react";
import {
  LockKeyhole,
  Shield,
  ShieldCheck,
  Lock,
  Monitor,
  Globe,
  WifiOff,
  ChevronRight,
  KeyRound,
  Clock3,
  ArrowRight,
  Eye,
  EyeOff,
  Mail,
  Download,
  Check,
  ShieldAlert,
  LogOut,
  History,
  X,
  Network,
  HardDrive,
  Smartphone,
  Copy,
} from "lucide-react";
import "./security.css";

const ticket = new URLSearchParams(location.hash.substring(1)).get("setup");
if (location.hash) history.replaceState(null, "", location.pathname);
const loginHint = "15–256 characters. A long, unique passphrase works well.";
const browserName = () =>
  /Android|iPhone|iPad/.test(navigator.userAgent)
    ? "Phone browser"
    : "Laptop browser";
function Password({
  title = "Master password",
  field = "password",
  fresh = false,
  focus = false,
}) {
  const [show, toggle] = useState(false);
  return (
    <label>
      {title}
      <div className="secretInput">
        <KeyRound />
        <input
          autoFocus={focus}
          name={field}
          autoComplete={fresh ? "new-password" : "current-password"}
          type={show ? "text" : "password"}
          placeholder={
            fresh ? "At least 15 characters" : "Enter master password"
          }
          minLength={fresh ? 15 : 1}
          maxLength={256}
          required
        />
        <button
          type="button"
          className="icon"
          onClick={() => toggle(!show)}
          aria-label={show ? "Hide password" : "Show password"}
        >
          {show ? <EyeOff /> : <Eye />}
        </button>
      </div>
    </label>
  );
}
function Login({ info, api, onSuccess }) {
  const [error, fail] = useState(""),
    [busy, wait] = useState(false);
  const first = info.setup,
    unavailable = first && (!info.local || !ticket);
  async function submit(e) {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    if (first && data.password !== data.repeat) {
      fail("The two passwords do not match.");
      return;
    }
    wait(true);
    fail("");
    try {
      const res = await api(first ? "setup" : "login", {
        email: data.email,
        password: data.password,
        name: data.name,
        ticket: first ? ticket : undefined,
      });
      if (res.pending) {
        fail(
          res.revoked
            ? "This browser was revoked. Ask the recorder owner to approve it again."
            : "Waiting for approval. On the recorder, open Security and approve browser " +
                res.code +
                ". Then sign in again.",
        );
      } else onSuccess();
    } catch (e) {
      fail(e.message);
    } finally {
      wait(false);
    }
  }
  return (
    <div className="authShell">
      <div className="authBox">
        <div className="authArt">
          <div className="brand">
            <img src="/icon.svg" />
            TapoSync
          </div>
          <div className="scope" aria-hidden="true">
            <div className="ticks" />
            <div className="focal">
              <div className="optic">
                <LockKeyhole />
              </div>
            </div>
            <i />
            <b />
          </div>
          <div className="authFoot">
            <span>
              <ShieldCheck />
              Private recorder
            </span>
            <p>
              Recording and backups can continue while this dashboard is locked.
            </p>
          </div>
        </div>
        <div className="authForm">
          <div className="authTag">
            {info.local ? <Monitor /> : <Network />}
            {info.local ? "Recorder laptop" : "Private network"}
          </div>
          <h1>{first ? "Create your login" : "Sign in to TapoSync"}</h1>
          <p>
            {first
              ? "Set the email and master password you’ll use to access this recorder."
              : "Use the email and master password you set on the recorder."}
          </p>
          {unavailable ? (
            <div className="hint">
              <ShieldAlert />
              Open TapoSync from the recorder’s tray icon to create the first
              login.
            </div>
          ) : (
            <form onSubmit={submit}>
              <label>
                Login email
                <div className="secretInput">
                  <Mail />
                  <input
                    autoComplete="username"
                    type="email"
                    name="email"
                    placeholder="you@example.com"
                    maxLength={254}
                    required
                  />
                </div>
              </label>
              <Password fresh={first} />
              {first && (
                <Password
                  title="Confirm master password"
                  field="repeat"
                  fresh
                />
              )}
              {!info.local && (
                <label>
                  Device name
                  <input
                    name="name"
                    defaultValue={browserName()}
                    maxLength={48}
                    required
                  />
                </label>
              )}
              {error && (
                <div className="hint amber" role="alert">
                  {error}
                </div>
              )}
              <button disabled={busy} className="primary">
                {busy ? "Checking…" : first ? "Create login" : "Sign in"}
                <ArrowRight />
              </button>
            </form>
          )}
          <small className="authNote">
            <Lock />
            {first
              ? "Your email is a local login ID. No email is sent."
              : "Access is limited to authorized browsers."}
          </small>
        </div>
      </div>
    </div>
  );
}
export function Gate({ api, Dashboard }) {
  const [info, set] = useState(null),
    [offline, fail] = useState(false);
  const check = () =>
    api("access")
      .then((r) => {
        set(r);
        fail(false);
      })
      .catch(() => fail(true));
  useEffect(() => {
    check();
  }, []);
  const locked = () => set((v) => ({ ...v, setup: false, signed: false }));
  if (info?.signed) return <Dashboard lock={locked} />;
  if (!info)
    return (
      <div className="empty">
        {offline ? (
          <button onClick={check}>Reconnect to recorder</button>
        ) : (
          "Connecting to recorder…"
        )}
      </div>
    );
  return (
    <Login
      info={info}
      api={api}
      onSuccess={() => set({ ...info, signed: true, setup: false })}
    />
  );
}

export function useAutoLock(api, minutes, lock) {
  useEffect(() => {
    if (!minutes) return;
    let last = Date.now(),
      sent = 0,
      done = false;
    function expire() {
      if (done) return;
      done = true;
      lock();
      api("logout", {}).catch(() => {});
    }
    function active(e) {
      if (!e.isTrusted || done) return;
      if (Date.now() - last >= minutes * 60000) {
        expire();
        return;
      }
      last = Date.now();
      if (last - sent > 10000) {
        sent = last;
        api("activity", {}).catch((e) => {
          if (e.message === "Sign in again.") expire();
        });
      }
    }
    const actions = [
      "pointerdown",
      "keydown",
      "pointermove",
      "wheel",
      "touchstart",
    ];
    actions.forEach((a) =>
      window.addEventListener(a, active, { passive: true }),
    );
    const tick = () => {
      if (Date.now() - last >= minutes * 60000) expire();
    };
    const timer = setInterval(tick, 1000);
    document.addEventListener("visibilitychange", tick);
    return () => {
      clearInterval(timer);
      actions.forEach((a) => window.removeEventListener(a, active));
      document.removeEventListener("visibilitychange", tick);
    };
  }, [minutes]);
}

const actions = {
  updates: "Install update",
  schedules: "Save schedule",
  password: "Change master password",
  approve: "Approve browser",
  revoke: "Revoke browser",
  select: "Set password laptop",
  encryption: "Update recording encryption",
  export: "Back up recovery key",
  idle: "Change lock timer",
  tailscale: "Change Tailscale access",
  "export-folder": "Change remote export folder access",
  settings: "Apply storage settings",
  cameras: "Save camera settings",
  pin: "Change clip protection",
  "delete-local": "Delete local video",
  "clear-queue": "Clear upload queue",
  automatic: "Confirm automatic downloads",
  remote: "Enable Remote Tapo",
  link: "Connect cloud account",
  unlink: "Disconnect cloud account",
};
export function Confirm({ request, close, api, tell, lock }) {
  const [error, fail] = useState(""),
    [busy, wait] = useState(false);
  const action = request.url.startsWith("remote/automatic/")
    ? "automatic"
    : request.url.startsWith("security/")
      ? request.url.split("/")[1]
      : request.url.split("/")[0];
  const changing = action === "password";
  const deletingProfile =
    action === "schedules" && request.data.action === "delete";
  const label = deletingProfile ? "Delete profile" : actions[action];
  async function submit(e) {
    e.preventDefault();
    const f = Object.fromEntries(new FormData(e.target));
    if (changing && f.password !== f.repeat) {
      fail("Passwords do not match.");
      return;
    }
    wait(true);
    try {
      const result = await api(request.url, {
        ...request.data,
        confirmPassword: f.confirmPassword,
        ...(changing ? { password: f.password } : {}),
      });
      if (action === "export") {
        const url = URL.createObjectURL(
          new Blob([result.kit], { type: "application/octet-stream" }),
        );
        const a = document.createElement("a");
        a.href = url;
        a.download = "TapoSync-recovery.key";
        a.click();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
      }
      if (changing) {
        lock();
        return;
      }
      if (action === "clear-queue") {
        close(true);
        tell(
          "Queue cleared · " +
            result.skipped +
            " skipped. Existing files kept.",
        );
        return;
      }
      if (action === "delete-local") {
        close(true);
        tell(
          "Deleted " +
            result.removed +
            " local " +
            (result.removed === 1 ? "video." : "videos.") +
            (result.skipped
              ? " Skipped " +
                result.skipped +
                " busy, protected, unavailable or changed. Refresh and retry."
              : " Cloud copies unchanged."),
        );
        return;
      }
      close(true);
      tell(
        action === "export"
          ? "Recovery key backup downloaded"
          : "Changes saved",
      );
    } catch (e) {
      fail(e.message);
    } finally {
      wait(false);
    }
  }
  return (
    <div className="mask confirm">
      <section className="dialog" role="dialog" aria-modal="true">
        <div className="row">
          <h2>{label}</h2>
          <button
            className="icon"
            aria-label="Cancel"
            disabled={busy}
            onClick={() => close(false)}
          >
            <X />
          </button>
        </div>
        <form onSubmit={submit}>
          <p>
            {request.message ||
              "Confirm this change with your master password."}
          </p>
          <Password
            title="Current master password"
            field="confirmPassword"
            focus
          />
          {changing && (
            <>
              <Password title="New master password" fresh />
              <small>{loginHint}</small>
              <Password title="Confirm new password" field="repeat" fresh />
            </>
          )}
          {error && (
            <div className="hint amber" role="alert">
              {error}
            </div>
          )}
          <button
            className={
              action === "delete-local" || deletingProfile
                ? "delete-local"
                : "primary"
            }
            disabled={busy}
          >
            <ShieldCheck />
            {busy ? "Checking…" : label}
          </button>
        </form>
      </section>
    </div>
  );
}
function TailscaleAccess({ network, change, folder, approved }) {
  const [copied, setCopied] = useState("");
  const { enabled, url, status, fingerprint } = network;
  async function copyUrl() {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(url);
    } catch {
      setCopied("manual");
    }
  }
  return (
    <div className="tail-access">
      <label className="row toggle">
        <b>Tailscale access</b>
        <span className="inline">
          {enabled ? "On" : "Off"}
          <input
            role="switch"
            type="checkbox"
            aria-label="Tailscale access"
            checked={enabled}
            onChange={() =>
              change(
                "tailscale",
                { enabled: !enabled },
                enabled
                  ? "Stop remote transfers, revoke folder access and sign out Tailscale browsers? Browser approvals stay on the list."
                  : "Allow HTTPS sign-in on this recorder’s Tailscale IPv4 address, port 8443? Devices with network access still need your login and browser approval. The setting persists across restarts. LAN access stays unchanged.",
              )
            }
          />
        </span>
      </label>
      <small role="status" className={url ? "green" : enabled ? "amber" : ""}>
        {enabled
          ? status
          : "Connect from your other devices using Tailscale. LAN access is independent."}
      </small>
      {enabled && (
        <div className="export-access">
          <label className="row toggle">
            <b>Save to recorder from Tailscale</b>
            <input
              type="checkbox"
              role="switch"
              aria-label="Save to recorder from Tailscale"
              disabled={!folder && !approved}
              checked={approved}
              onChange={() =>
                change(
                  "export-folder",
                  { enabled: !approved, folder },
                  approved
                    ? "Stop allowing remote exports to this folder?"
                    : "Allow approved Tailscale browsers with the master password to save unencrypted videos to " +
                        folder +
                        "? Any sync service watching it will receive these files.",
                )
              }
            />
          </label>
          <small>
            {folder ||
              "First save selected recordings to a folder on this recorder."}
          </small>
          {folder && (
            <small>
              Changing the last folder or turning off Tailscale revokes this
              permission. Browser downloads work independently.
            </small>
          )}
        </div>
      )}
      {url && (
        <>
          <div className="inline tail-url">
            <a href={url} target="_blank" rel="noreferrer">
              {url}
            </a>
            <button className="ghost" onClick={copyUrl}>
              {copied === url ? <Check /> : <Copy />}
              {copied === url
                ? "Copied"
                : copied === "manual"
                  ? "Select the link to copy"
                  : "Copy link"}
            </button>
          </div>
          <small>
            Open this link on a device connected to your tailnet. Verify the
            self-signed certificate before signing in. Match the request code
            under Authorized browsers below, approve it here, then sign in
            again.
          </small>
          <details>
            <summary>Verify HTTPS certificate</summary>
            <small>
              Compare this SHA-256 fingerprint with the certificate on your
              other device. If it differs, stop before entering your password.
            </small>
            <code>{fingerprint.match(/../g).join(":")}</code>
            <a href="/api/security/tailscale-certificate" download>
              <Download /> Download public certificate
            </a>
          </details>
        </>
      )}
    </div>
  );
}

export function Security({ api, save, lock }) {
  const [sec, set] = useState(null),
    [error, fail] = useState(""),
    [limit, more] = useState(10);
  const reload = () =>
    api("security")
      .then((v) => {
        set(v);
        fail("");
      })
      .catch((e) => fail(e.message));
  useEffect(() => {
    reload();
    let t = setInterval(reload, 8000);
    return () => clearInterval(t);
  }, []);
  if (!sec)
    return <div className="hint">{error || "Loading security settings…"}</div>;
  function doIt(action, data = {}, msg = "") {
    save("security/" + action, data, reload, msg);
  }
  const time = (t) =>
    new Date(t * 1000).toLocaleString("en-GB", {
      day: "numeric",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  const pending = sec.devices.filter((d) => d.status === "pending").length;
  return (
    <div className="security">
      <section className="panel statusStrip">
        <div className="inline">
          <span className="shieldSeal">
            <ShieldCheck />
          </span>
          <div>
            <h2>Master login active</h2>
            <small>{sec.email}</small>
          </div>
        </div>
        <button onClick={lock}>
          <Lock />
          Lock dashboard
        </button>
      </section>
      {error && <div className="hint amber">{error}</div>}
      <div className="two">
        <section className="panel stack">
          <h2>
            <KeyRound />
            Sign-in & lock
          </h2>
          <div className="row">
            <span>Lock after inactivity</span>
            <select
              aria-label="Inactivity timeout"
              disabled={!sec.local}
              value={sec.idle}
              onChange={(e) => doIt("idle", { minutes: +e.target.value })}
            >
              {[1, 5, 10, 15, 30, 60].map((n) => (
                <option key={n} value={n}>
                  {n} min
                </option>
              ))}
            </select>
          </div>
          <div>
            <b>Password changes</b>
            <small>
              {sec.selected ? "Selected browser" : "Recorder laptop"} ·{" "}
              {sec.trusted}
            </small>
          </div>
          <small>
            Five failed checks from one address pause sign-in for five minutes.
            Locking leaves the recorder active.
          </small>
          {sec.canChange ? (
            <button
              onClick={() =>
                doIt(
                  "password",
                  {},
                  "Changing the password signs out every browser. Earlier recovery backups still use their original password.",
                )
              }
            >
              <KeyRound />
              Change password
            </button>
          ) : (
            <div className="hint">
              Only the selected laptop can change the password.
            </div>
          )}
          {sec.local && sec.selected && (
            <button
              onClick={() =>
                doIt(
                  "select",
                  { device: "" },
                  "Return password changes to this recorder only?",
                )
              }
            >
              Use recorder laptop
            </button>
          )}
        </section>
        <section className="panel stack">
          <h2>
            <HardDrive />
            Recording encryption
          </h2>
          <div className="row">
            <span>Local archive & cloud</span>
            <span className={"pill " + (sec.encrypted ? "green" : "")}>
              <i />
              {sec.encrypted ? "On" : "Off"}
            </span>
          </div>
          <small>
            Protect new finalized videos and thumbnails with AES-256-GCM.
            Existing files and temporary capture data are unchanged. Playback
            and exports unlock through the dashboard.
          </small>
          {sec.local && (
            <>
              <button
                onClick={() =>
                  doIt(
                    "encryption",
                    { enabled: !sec.encrypted },
                    sec.encrypted
                      ? "New clips and backups will be plaintext. Previously encrypted files keep their protection."
                      : "Save a recovery key backup after enabling this. Without the key, losing this Windows profile could mean losing your encrypted recordings.",
                  )
                }
              >
                <Lock />
                {sec.encrypted ? "Disable" : "Enable"} encryption
              </button>
              {sec.hasKey && (
                <button
                  onClick={() =>
                    doIt(
                      "export",
                      {},
                      "Store this key file away from the recorder. Recovery requires the master password you use for this export.",
                    )
                  }
                >
                  <Download />
                  Back up recovery key
                </button>
              )}
            </>
          )}
        </section>
      </div>
      <section className="panel stack">
        <div className="row">
          <h2>
            <Network />
            Network exposure
          </h2>
          <span className={"pill " + (!sec.lan ? "green" : "")}>
            <i />
            {sec.lan ? "LAN enabled" : "LAN disabled"}
          </span>
        </div>
        {sec.local ? (
          <>
            <small>
              {sec.lan
                ? "LAN sign-in requires HTTPS, a private source address, and browser approval."
                : "LAN access requires an explicit launch option."}
            </small>
            <TailscaleAccess
              network={sec.tailscale}
              change={doIt}
              folder={sec.exportFolder}
              approved={sec.folderApproved}
            />
            {sec.ports === null ? (
              <p>Windows did not provide listener information.</p>
            ) : sec.ports.length ? (
              sec.ports.map((p, i) => (
                <div key={i} className="securityLine">
                  <div>
                    <b>{p.app}</b>
                    <small>
                      TCP · {p.address}:{p.port}
                    </small>
                  </div>
                  <span className="pill">
                    {p.loopback
                      ? "This laptop"
                      : p.address === sec.lan
                        ? "Private LAN"
                        : p.address === sec.tailscale.ip
                          ? "Tailscale"
                          : "Check binding"}
                  </span>
                </div>
              ))
            ) : (
              <small>No active TCP listeners detected.</small>
            )}
            <small>
              Includes TapoSync and its helper processes. Refreshes every eight
              seconds.
            </small>
          </>
        ) : (
          <small>
            This browser connects from {sec.ip}. Manage network settings on the
            recorder.
          </small>
        )}
      </section>
      {sec.local && (
        <>
          <section className="panel stack">
            <div className="row">
              <h2>
                <Monitor />
                Authorized browsers
              </h2>
              <span className="pill">{pending} pending</span>
            </div>
            <small>
              Approve only requests you recognize. Match the code shown on the
              other browser. A selected laptop must use the same browser and
              private IP to change the password.
            </small>
            {sec.devices.map((d) => (
              <div className="securityLine" key={d.id}>
                <div>
                  <b>
                    {d.name} {d.id === sec.current ? " · This browser" : ""}
                  </b>
                  <small>
                    {d.tailscale && "Tailscale · "}
                    {d.ip} · {d.status} · {d.id.slice(-6)} · {time(d.seen)}
                  </small>
                </div>
                <div className="inline">
                  {d.id === sec.selected ? (
                    <span className="pill green">Password laptop</span>
                  ) : (
                    d.status === "approved" &&
                    !d.tailscale &&
                    d.ip !== "127.0.0.1" && (
                      <button
                        onClick={() =>
                          doIt(
                            "select",
                            { device: d.id },
                            "Restrict password changes to " +
                              d.name +
                              " at " +
                              d.ip +
                              "?",
                          )
                        }
                      >
                        Select laptop
                      </button>
                    )
                  )}
                  {d.id !== sec.current && (
                    <>
                      {d.status !== "approved" && (
                        <button
                          onClick={() =>
                            doIt(
                              "approve",
                              { device: d.id },
                              "Allow " +
                                d.name +
                                " at " +
                                d.ip +
                                " to sign in and access recordings?",
                            )
                          }
                        >
                          Approve
                        </button>
                      )}
                      {d.status !== "revoked" && (
                        <button
                          onClick={() =>
                            doIt(
                              "revoke",
                              { device: d.id },
                              "Sign out " +
                                d.name +
                                " and revoke this browser? If selected, password changes return to the recorder.",
                            )
                          }
                        >
                          Revoke
                        </button>
                      )}
                    </>
                  )}
                </div>
              </div>
            ))}
          </section>
          <section className="panel stack">
            <h2>
              <History />
              Security activity
            </h2>
            {sec.audit.slice(0, limit).map((a) => (
              <div key={a.id} className="securityLine">
                <div>
                  <b className={a.action.startsWith("Failed") ? "failed" : ""}>
                    {a.action}
                  </b>
                  {a.detail && " · " + a.detail}
                  <small>
                    {a.ip} {a.browser && " · " + a.browser}
                  </small>
                </div>
                <small>{time(a.ts)}</small>
              </div>
            ))}
            {sec.audit.length > limit && (
              <button onClick={() => more(limit + 20)}>Show more</button>
            )}
          </section>
        </>
      )}
    </div>
  );
}
