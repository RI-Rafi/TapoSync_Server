import { useEffect, useState } from "react";
import {
  CloudUpload,
  Download,
  History,
  KeyRound,
  ShieldCheck,
  Settings2,
  Cloud,
} from "lucide-react";
import "./backups.css";

const destinations = {
  drive: "Google Drive",
  mega: "MEGA",
  both: "Google Drive + MEGA",
};
const actions = {
  key: "Recovery key",
  settings: "Backup settings",
  now: "Back up now",
  download: "Download backup",
  restore: "Restore backup",
};
const when = (t) => new Date(t * 1000).toLocaleString();
const endpoint = "system-backup";
function localFile(file: File): Promise<string> {
  if (!file || file.size > 16 * 1024 * 1024)
    throw Error("Select a .tsb backup of up to 16 MB.");
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1]);
    reader.onerror = () => reject(Error("Unable to read backup."));
    reader.readAsDataURL(file);
  });
}
function download(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function BackupAction({ action, setup, info, st, api, close, finish, Modal }) {
  const [error, fail] = useState(""),
    [busy, wait] = useState(false),
    [key, setKey] = useState(""),
    [provider, choose] = useState("file"),
    [files, list] = useState(null),
    [preview, show] = useState(null);
  const [opts, edit] = useState({
    ...info.prefs,
    enabled: setup || info.prefs.enabled,
  });
  const [password, confirm] = useState("");
  const listing = provider !== "file" && !files;
  const label =
    action === "restore"
      ? preview
        ? "Restore configuration"
        : listing
          ? "Find backups"
          : "Preview backup"
      : action === "key"
        ? "Show recovery key"
        : action === "settings"
          ? "Save settings"
          : actions[action];
  async function submit(e) {
    e.preventDefault();
    if (busy) return;
    const form = new FormData(e.currentTarget);
    fail("");
    wait(true);
    try {
      const send = (op, args = {}) =>
        api(endpoint + "/" + op, { ...args, confirmPassword: password });
      if (action === "key") {
        setKey((await send("key")).key);
        confirm("");
        return;
      }
      if (action === "restore") {
        if (preview) {
          const kit = form.get("kit") as File;
          if (kit && kit.size > 4096)
            throw Error("Select the Security recovery key file.");
          const result = await send("restore", {
            key,
            ticket: preview.ticket,
            matchFiles: form.has("match"),
            retired: form.has("retired"),
            kit: kit ? await kit.text() : "",
            kitPassword: form.get("kitPassword") || "",
          });
          finish(
            "Restored " +
              result.clips +
              " recordings in the catalogue, including " +
              result.local +
              " matched local files. Reconnect any missing cloud accounts and check camera status.",
          );
          return;
        }
        if (listing) {
          const result = await send("list", { provider });
          if (!result.files.length)
            throw Error(
              "No backups found. Try another account or a downloaded file.",
            );
          list(result.files);
          return;
        }
        const source =
          provider === "file"
            ? { file: await localFile(form.get("backup") as File) }
            : { provider, ...files[Number(form.get("index"))] };
        show(await send("preview", { ...source, key }));
        return;
      }
      if (action === "download") {
        const response = await fetch("/api/" + endpoint + "/download", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-TapoSync": "1" },
          body: JSON.stringify({ confirmPassword: password }),
        });
        if (!response.ok) throw Error((await response.json()).detail);
        download(
          await response.blob(),
          response.headers.get("Content-Disposition")?.split('"')[1] ||
            "TapoSync.tsb",
        );
        finish("Encrypted backup downloaded.");
        return;
      }
      await send(action, action === "settings" ? { prefs: opts } : {});
      finish(
        action === "settings"
          ? "Backup settings saved."
          : "Backup requested. Check each destination below for verification.",
      );
    } catch (err) {
      fail(err.message || "Could not complete this action.");
    } finally {
      wait(false);
    }
  }
  return (
    <Modal
      name={actions[action]}
      onClose={() => {
        if (!busy) close();
      }}
    >
      {action === "key" && key ? (
        <div className="stack backup-key">
          <p>
            Save this key in a password manager or offline, separately from your
            backups. Anyone with both can read your camera credentials.
          </p>
          <code>{key}</code>
          <button
            onClick={() =>
              download(new Blob([key + "\n"]), "TapoSync-system-recovery.txt")
            }
          >
            <Download />
            Save key file
          </button>
          <button
            className="primary"
            onClick={() =>
              finish(
                "Key generated. Keep it safe and configure your automatic backups.",
                true,
              )
            }
          >
            I saved my key
          </button>
        </div>
      ) : (
        <form className="backup-form" onSubmit={submit}>
          {action === "key" && (
            <p>
              {info.ready
                ? "View the key for this recorder’s system backups."
                : "Create a recovery key for this recorder. Keep it outside your cloud backup folder. You will need it on the replacement computer."}
            </p>
          )}
          {action === "settings" && (
            <>
              <label className="row toggle">
                Automatic backups
                <input
                  type="checkbox"
                  checked={opts.enabled}
                  onChange={(e) => edit({ ...opts, enabled: e.target.checked })}
                />
              </label>
              <div className="two">
                <label>
                  Destination
                  <select
                    value={opts.destination}
                    onChange={(e) =>
                      edit({ ...opts, destination: e.target.value })
                    }
                  >
                    {Object.entries(destinations).map(([v, name]) => (
                      <option key={v} value={v}>
                        {name}
                      </option>
                    ))}
                  </select>
                </label>
                <label>
                  Versions to keep
                  <select
                    value={opts.keep}
                    onChange={(e) =>
                      edit({ ...opts, keep: Number(e.target.value) })
                    }
                  >
                    {[3, 5, 10].map((v) => (
                      <option key={v} value={v}>
                        {v} per account
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <label className="row toggle">
                Include recording catalogue
                <input
                  type="checkbox"
                  checked={opts.catalogue}
                  onChange={(e) =>
                    edit({ ...opts, catalogue: e.target.checked })
                  }
                />
              </label>
              <small>
                Changes are backed up after one quiet minute. The latest file is
                verified daily. When included, catalogue changes are also
                checked every six hours. Older verified versions beyond your
                limit are permanently removed.
              </small>
              <label className="inline">
                <input type="checkbox" required />I saved the recovery key
                separately.
              </label>
            </>
          )}
          {(action === "download" || action === "now") && (
            <p>
              Create an encrypted copy of settings and camera credentials
              {info.prefs.catalogue ? " with recording metadata" : ""}{" "}
              {action === "download"
                ? "on this computer"
                : "on " + destinations[info.prefs.destination]}
              . Video files and dashboard access are excluded.
            </p>
          )}
          {action === "restore" && !preview && (
            <>
              <small>
                Use a fresh recorder. Set its archive folder in Storage first.
                You can connect the original account under Cloud backup or
                choose a downloaded file.
              </small>
              <label>
                Restore from
                <select
                  value={provider}
                  onChange={(e) => {
                    choose(e.target.value);
                    list(null);
                    fail("");
                  }}
                >
                  <option value="file">Local backup file</option>
                  {["drive", "mega"].map((p) => (
                    <option key={p} value={p} disabled={!st.linked.includes(p)}>
                      {destinations[p]}
                      {!st.linked.includes(p) ? " · Connect first" : ""}
                    </option>
                  ))}
                </select>
              </label>
              {provider === "file" ? (
                <label>
                  Encrypted backup
                  <input required type="file" name="backup" accept=".tsb" />
                </label>
              ) : (
                files && (
                  <label>
                    Version · newest first
                    <select name="index">
                      {files.map((f, i) => (
                        <option value={i} key={f.identity}>
                          {f.name}
                        </option>
                      ))}
                    </select>
                  </label>
                )
              )}
              {!listing && (
                <label>
                  System recovery key
                  <input
                    required
                    autoComplete="off"
                    type="password"
                    value={key}
                    onChange={(e) => setKey(e.target.value)}
                    placeholder="TS1-…"
                  />
                </label>
              )}
            </>
          )}
          {preview && (
            <>
              <div className="backup-review">
                <b>Verified · {when(preview.created)}</b>
                {preview.cameras.map((cam, i) => (
                  <div key={i}>
                    {cam.name} · {cam.host || cam.source}
                    {cam.automatic ? " · SD access" : ""}
                  </div>
                ))}
                <div>
                  {preview.profiles} profiles · {preview.clips} recordings ·{" "}
                  {preview.copies} cloud copies
                </div>
                <div>Original archive · {preview.archive}</div>
                <div>New archive · {preview.target}</div>
                <div>
                  {preview.disk} GB allocation ·{" "}
                  {Math.max(0, preview.free / 1e9).toFixed(1)} GB free ·{" "}
                  {preview.ram} MB buffer before RAM limits
                </div>
                {preview.providers.map((p) => (
                  <div key={p}>
                    {destinations[p]} ·{" "}
                    {st.linked.includes(p)
                      ? "Connected"
                      : "Reconnect after restore"}
                  </div>
                ))}
              </div>
              <small>
                Restoring replaces camera settings and schedules and can start
                recording immediately. Review camera addresses first. Cloud
                deletion stays off. Verify any folder cameras before enabling
                them.
              </small>
              {preview.kit && (
                <>
                  <label>
                    Original media recovery kit
                    <input type="file" name="kit" required accept=".key" />
                  </label>
                  <label>
                    Password used when exporting the media kit
                    <input
                      type="password"
                      name="kitPassword"
                      autoComplete="off"
                      required
                    />
                  </label>
                </>
              )}
              <label className="inline">
                <input type="checkbox" name="match" />
                Match recordings already copied into the new archive by path and
                size. Normal retention will apply.
              </label>
              <label className="inline">
                <input type="checkbox" name="retired" required />
                The previous recorder has been stopped. Transfer its cameras and
                cloud recording folders to this computer.
              </label>
            </>
          )}
          <label>
            Current dashboard password
            <input
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => confirm(e.target.value)}
            />
          </label>
          {error && (
            <small className="amber" role="alert">
              {error}
            </small>
          )}
          <button className="primary" disabled={busy}>
            {busy ? "Working…" : label}
          </button>
        </form>
      )}
    </Modal>
  );
}

export default function Backups({ st, api, Modal }) {
  const [info, set] = useState(null),
    [action, open] = useState(""),
    [message, tell] = useState(""),
    [error, fail] = useState("");
  async function refresh() {
    try {
      set(await api(endpoint));
      fail("");
    } catch (e) {
      fail(e.message);
    }
  }
  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 5000);
    return () => clearInterval(timer);
  }, []);
  async function finish(text, setup = false) {
    open("");
    tell(text);
    await refresh();
    if (setup && !info.prefs.enabled) open("setup");
  }
  const prefs = info?.prefs;
  return (
    <section className="panel stack system-backup">
      <div className="row">
        <h2>System configuration backup</h2>
        <span className="inline backup-badge">
          <ShieldCheck /> AES-256-GCM
        </span>
      </div>
      {error && (
        <small role="alert" className="amber">
          {error}
        </small>
      )}
      {info && (
        <>
          <div className="backup-columns">
            <div>
              <b>
                {!info.ready
                  ? "Set up recovery"
                  : prefs.enabled
                    ? "Automatic backups on"
                    : "Automatic backups off"}
              </b>
              <p>
                Save settings, schedules and camera credentials. Dashboard
                passwords, cloud logins and videos stay out of the backup.
              </p>
              <small>
                {prefs.catalogue
                  ? "Recording catalogue included · every 6 hours"
                  : "Configuration only"}{" "}
                · Keep {prefs.keep} versions
              </small>
              {info.media && (
                <small className="amber">
                  Keep a separate media recovery kit from Security for encrypted
                  footage.
                </small>
              )}
            </div>
            <div className="backup-status">
              {(prefs.destination === "both"
                ? ["drive", "mega"]
                : [prefs.destination]
              ).map((p) => {
                const state = info.providers[p];
                return (
                  <div key={p}>
                    <div className="row">
                      <b className="inline">
                        <Cloud />
                        {destinations[p]}
                      </b>
                      <span>
                        {!st.linked.includes(p)
                          ? "Disconnected"
                          : info.busy
                            ? "Working…"
                            : info.requested
                              ? "Queued"
                              : state.error
                                ? "Check account"
                                : info.pending
                                  ? "Changes pending"
                                  : state.verified
                                    ? "Verified"
                                    : "No backup yet"}
                      </span>
                    </div>
                    <small>
                      {!st.linked.includes(p)
                        ? "Connect this account in Cloud backup."
                        : state.error ||
                          (state.last
                            ? "Last backup · " +
                              when(state.last) +
                              " · " +
                              state.count +
                              " saved"
                            : "Backups appear in TapoSync / System Backups.")}
                    </small>
                    {state.verified && (
                      <small>Last verified · {when(state.verified)}</small>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
          <div className="inline backup-actions">
            {info.ready && (
              <>
                <button
                  className="primary"
                  disabled={info.busy || info.requested}
                  onClick={() => open("now")}
                >
                  <CloudUpload />
                  Back up now
                </button>
                <button onClick={() => open("settings")}>
                  <Settings2 />
                  Settings
                </button>
                <button onClick={() => open("download")}>
                  <Download />
                  Download backup
                </button>
              </>
            )}
            <button
              className={info.ready ? "" : "primary"}
              onClick={() => open("key")}
            >
              <KeyRound />
              {info.ready ? "Recovery key" : "Create recovery key"}
            </button>
            <button onClick={() => open("restore")}>
              <History />
              Restore backup
            </button>
          </div>
          {message && <small role="status">{message}</small>}
          {action && (
            <BackupAction
              key={action}
              action={action === "setup" ? "settings" : action}
              setup={action === "setup"}
              info={info}
              st={st}
              api={api}
              Modal={Modal}
              close={() => open("")}
              finish={finish}
            />
          )}
        </>
      )}
    </section>
  );
}
