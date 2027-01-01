package hx.updatecheck;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.Application;
import android.app.DownloadManager;
import android.content.Context;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.drawable.ColorDrawable;
import android.net.Uri;
import android.os.Bundle;
import android.os.Environment;
import android.os.Handler;
import android.os.Looper;
import android.text.SpannableStringBuilder;
import android.text.Spanned;
import android.text.method.LinkMovementMethod;
import android.text.style.ClickableSpan;
import android.util.Log;
import android.view.View;
import android.view.ViewTreeObserver;
import android.view.WindowManager;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.lang.ref.WeakReference;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.regex.Pattern;

/**
 * Update checker for the MovieBox build in this repository.
 *
 * It checks releases/latest of the release repository, offers the single signed MovieBox
 * APK, runs automatically on app start (throttled) and adds a
 * "Check for updates" row above the privacy row in MovieBox's own settings list.
 */
public final class YudharnUpdateCheck {
    private static final String TAG = "YudharnUpdateCheck";
    /** Replaced at build time with the release repo, e.g. "yudharn/YouTube-Patched". */
    private static final String REPO = "@RELEASE_REPO@";
    /** Replaced at build time with this build's MovieBox patch bundle version (no leading v). */
    private static final String PATCH_VERSION = "@MB_PATCH_VERSION@";
    private static final String PREFS = "yudharn_update_check";
    private static final String PREF_SKIPPED = "skipped_tag";
    private static final String PREF_LAST_CHECK = "last_check";
    private static final long CHECK_INTERVAL_MS = 5 * 60 * 1000L;
    /** Wait briefly after an activity resumes before attaching the dialog to it. */
    private static final long SHOW_DELAY_MS = 800L;

    private static final String PACKAGE = "com.community.oneroom";
    private static final String ROW_TITLE = "Check for updates";
    private static final String SETTINGS_ASSET = "hx_settings_menu";

    private static volatile boolean installed;
    private static volatile boolean running;
    private static volatile boolean checkedThisProcess;
    private static volatile Update pendingUpdate;
    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static WeakReference<Activity> resumedActivity = new WeakReference<Activity>(null);
    private static boolean resumed;
    private static final Runnable DELIVER = new Runnable() {
        @Override
        public void run() {
            deliverPendingUpdate();
        }
    };

    private YudharnUpdateCheck() {
    }

    /**
     * Called from the start of hx.menu.SettingsEntry.installIfEnabled(Context). Registers our own
     * lifecycle callbacks for the update check and the extra settings row.
     */
    public static synchronized void install(Context context) {
        if (installed || context == null) return;
        try {
            if (!PACKAGE.equals(context.getPackageName())) return;
            Config config = Config.load(context);
            if (config == null) return;
            Context appContext = context.getApplicationContext();
            if (!(appContext instanceof Application)) return;
            ((Application) appContext).registerActivityLifecycleCallbacks(new Lifecycle(config));
            installed = true;
            Log.i(TAG, "update checker installed");
        } catch (Throwable t) {
            Log.w(TAG, "could not install update checker", t);
        }
    }

    private static final class Config {
        final String settingsActivity;
        final int listId;
        final int titleId;
        final int privacyTitleId;
        final String itemInserter;
        final String headerCountGetter;
        final String itemBackgroundField;

        private Config(Properties p) throws Exception {
            this.settingsActivity = require(p, "settings_activity");
            this.listId = Integer.decode(require(p, "list_id")).intValue();
            this.titleId = Integer.decode(require(p, "title_id")).intValue();
            this.privacyTitleId = Integer.decode(require(p, "privacy_title_id")).intValue();
            this.itemInserter = require(p, "item_inserter");
            this.headerCountGetter = require(p, "header_count_getter");
            this.itemBackgroundField = require(p, "item_background_field");
        }

        private static String require(Properties p, String key) throws Exception {
            String value = p.getProperty(key);
            if (value == null) throw new Exception(SETTINGS_ASSET + " lacks " + key);
            return value;
        }

        static Config load(Context context) {
            InputStream in = null;
            try {
                in = context.getAssets().open(SETTINGS_ASSET);
                Properties p = new Properties();
                p.load(in);
                return new Config(p);
            } catch (Throwable t) {
                Log.w(TAG, "cannot read " + SETTINGS_ASSET, t);
                return null;
            } finally {
                if (in != null) {
                    try {
                        in.close();
                    } catch (Throwable ignored) {
                    }
                }
            }
        }
    }

    private static final class Lifecycle implements Application.ActivityLifecycleCallbacks {
        private final Config config;
        private final Map<Activity, ViewTreeObserver.OnGlobalLayoutListener> listeners =
                new HashMap<Activity, ViewTreeObserver.OnGlobalLayoutListener>();

        Lifecycle(Config config) {
            this.config = config;
        }

        @Override
        public void onActivityResumed(final Activity activity) {
            resumedActivity = new WeakReference<Activity>(activity);
            resumed = true;
            try {
                if (config.settingsActivity.equals(activity.getClass().getName())) {
                    attachSettingsRow(activity);
                }
            } catch (Throwable t) {
                Log.w(TAG, "cannot graft settings row", t);
            }
            scheduleDelivery();
            check(activity);
        }

        @Override
        public void onActivityPaused(Activity activity) {
            if (resumedActivity.get() == activity) {
                resumed = false;
                resumedActivity = new WeakReference<Activity>(null);
                MAIN.removeCallbacks(DELIVER);
            }
        }

        private void attachSettingsRow(final Activity activity) {
            if (listeners.containsKey(activity) || activity.getWindow() == null) return;
            final View decor = activity.getWindow().getDecorView();
            if (decor == null) return;
            final RowGraft graft = new RowGraft(activity, config);
            final ViewTreeObserver.OnGlobalLayoutListener listener =
                    new ViewTreeObserver.OnGlobalLayoutListener() {
                        @Override
                        public void onGlobalLayout() {
                            try {
                                graft.place();
                            } catch (Throwable t) {
                                Log.w(TAG, "settings row graft failed", t);
                            }
                        }
                    };
            decor.getViewTreeObserver().addOnGlobalLayoutListener(listener);
            listeners.put(activity, listener);
            decor.post(new Runnable() {
                @Override
                public void run() {
                    try {
                        graft.place();
                    } catch (Throwable t) {
                        Log.w(TAG, "settings row graft failed", t);
                    }
                }
            });
        }

        @Override
        public void onActivityDestroyed(Activity activity) {
            ViewTreeObserver.OnGlobalLayoutListener listener = listeners.remove(activity);
            if (listener == null) return;
            try {
                if (activity.getWindow() != null) {
                    View decor = activity.getWindow().getDecorView();
                    if (decor != null) {
                        ViewTreeObserver observer = decor.getViewTreeObserver();
                        if (observer.isAlive()) observer.removeOnGlobalLayoutListener(listener);
                    }
                }
            } catch (Throwable ignored) {
            }
        }

        @Override
        public void onActivityCreated(Activity activity, Bundle savedInstanceState) {
        }

        @Override
        public void onActivityStarted(Activity activity) {
        }

        @Override
        public void onActivityStopped(Activity activity) {
        }

        @Override
        public void onActivitySaveInstanceState(Activity activity, Bundle outState) {
        }
    }

    // ---------------------------------------------------------------------------------------
    // Update check
    // ---------------------------------------------------------------------------------------

    /** The single signed MovieBox build published by this repository. */
    private static final class App {
        final String key;
        final String assetPattern;
        final String name;

        App(String key, String assetPattern, String name) {
            this.key = key;
            this.assetPattern = assetPattern;
            this.name = name;
        }

        static App of(Context context) {
            if (!PACKAGE.equals(context.getPackageName())) return null;
            return new App("mb",
                    "^MovieBox-[0-9].*\\.apk$",
                    "MovieBox");
        }
    }

    private static final class Update {
        App app;
        String tag;
        String releaseUrl;
        String assetName;
        String assetUrl;
        long assetSize;
        String remoteVersion;
        String installedVersion;
        String remotePatches;
        String installedPatches;
        boolean newer;
        boolean skipped;
        String error;
    }

    /**
     * Called when an activity resumes. Checks on app start once CHECK_INTERVAL_MS has passed, so
     * "Later" brings the dialog back on a later start and a newer release is always offered.
     */
    private static void check(final Activity activity) {
        try {
            if (running) return;
            final App app = App.of(activity);
            if (app == null) return;
            final SharedPreferences prefs = prefs(activity);
            final long now = System.currentTimeMillis();
            // Always check once per app process (cold start), even if the previous check
            // happened recently; throttle only repeated checks within this process.
            if (checkedThisProcess) {
                long last = prefs.getLong(PREF_LAST_CHECK, 0L);
                if (last > now) last = 0L; // clock moved back
                if (now - last < CHECK_INTERVAL_MS) return;
            }
            checkedThisProcess = true;
            running = true;

            new Thread(new Runnable() {
                @Override
                public void run() {
                    try {
                        final Update u = fetch(activity, app);
                        if (u.error != null) return; // don't throttle on transient network errors
                        if (!u.newer || u.skipped) {
                            prefs.edit().putLong(PREF_LAST_CHECK, now).apply();
                            return;
                        }
                        MAIN.post(new Runnable() {
                            @Override
                            public void run() {
                                pendingUpdate = u;
                                scheduleDelivery();
                            }
                        });
                    } catch (Throwable t) {
                        Log.w(TAG, "Update check failed", t);
                    } finally {
                        running = false;
                    }
                }
            }, TAG).start();
        } catch (Throwable t) {
            running = false;
            Log.w(TAG, "Update check failed", t);
        }
    }

    /** Delay briefly so a transient launcher/splash activity is not used for the dialog. */
    private static void scheduleDelivery() {
        MAIN.removeCallbacks(DELIVER);
        if (pendingUpdate != null) MAIN.postDelayed(DELIVER, SHOW_DELAY_MS);
    }

    private static boolean isTransientActivity(Activity activity) {
        String name = activity.getClass().getName();
        String simple = activity.getClass().getSimpleName().toLowerCase();
        return simple.contains("splash") || simple.contains("welcome") || name.contains(".splash.");
    }

    /**
     * Shows a pending update on the currently resumed activity. Runs on the main thread and
     * keeps the pending update until a dialog was actually attached to a stable activity.
     */
    private static void deliverPendingUpdate() {
        final Update u = pendingUpdate;
        if (u == null) return;
        final Activity activity = resumedActivity.get();
        if (!resumed || activity == null || activity.isFinishing() || activity.isDestroyed()) return;
        if (isTransientActivity(activity)) return;
        try {
            if (u.skipped || !u.newer) {
                pendingUpdate = null;
                return;
            }
            // Re-check skip status in case user skipped in another flow.
            String skipped = prefs(activity).getString(PREF_SKIPPED, "");
            if (u.tag != null && u.tag.equals(skipped)) {
                pendingUpdate = null;
                return;
            }
            AlertDialog dialog = showUpdateDialog(activity, u);
            if (dialog == null) return;
            pendingUpdate = null;
            // Mark as checked only after the dialog is actually visible.
            prefs(activity).edit().putLong(PREF_LAST_CHECK, System.currentTimeMillis()).apply();
        } catch (Throwable t) {
            Log.w(TAG, "cannot show pending update dialog", t);
        }
    }

    /** Manual check from the settings row: ignores the interval and "Skip this version". */
    private static void checkNow(final Activity activity, final App app) {
        if (running) {
            Toast.makeText(activity, "Already checking for updates…", Toast.LENGTH_SHORT).show();
            return;
        }
        running = true;

        final AlertDialog progress;
        try {
            progress = new AlertDialog.Builder(activity)
                    .setMessage("Checking for updates…")
                    .setCancelable(false)
                    .show();
        } catch (Throwable t) {
            running = false;
            Log.w(TAG, "cannot show progress dialog", t);
            return;
        }

        new Thread(new Runnable() {
            @Override
            public void run() {
                Update u = null;
                String failure = null;
                try {
                    u = fetch(activity, app);
                    if (u.error == null) {
                        prefs(activity).edit().putLong(PREF_LAST_CHECK, System.currentTimeMillis()).apply();
                    }
                } catch (Throwable t) {
                    Log.w(TAG, "Update check failed", t);
                    failure = "Could not reach GitHub. Check your internet connection and try again.";
                } finally {
                    running = false;
                }
                final Update result = u;
                final String message = failure != null ? failure
                        : (u != null ? u.error : "Could not check for updates.");
                activity.runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        try {
                            if (activity.isFinishing()) return;
                            if (progress.isShowing()) progress.dismiss();
                            if (message != null) {
                                showInfoDialog(activity, "Couldn't check for updates", message, null);
                            } else if (result.newer) {
                                pendingUpdate = null;
                                MAIN.removeCallbacks(DELIVER);
                                showUpdateDialog(activity, result);
                            } else {
                                showUpToDateDialog(activity, result);
                            }
                        } catch (Throwable t) {
                            Log.w(TAG, "cannot show update result", t);
                        }
                    }
                });
            }
        }, TAG).start();
    }

    private static Update fetch(Context context, App app) throws Exception {
        Update u = new Update();
        u.app = app;

        HttpURLConnection c = (HttpURLConnection) new URL(
                "https://api.github.com/repos/" + REPO + "/releases/latest").openConnection();
        c.setConnectTimeout(8000);
        c.setReadTimeout(15000);
        c.setRequestProperty("Accept", "application/vnd.github+json");
        c.setRequestProperty("User-Agent", "YouTube-Patched-update-check");
        String body;
        try {
            int code = c.getResponseCode();
            if (code != 200) {
                Log.i(TAG, "GitHub answered " + code);
                u.error = (code == 403 || code == 429)
                        ? "GitHub is limiting requests from your network right now. Try again in a while."
                        : "GitHub answered with error " + code + ". Try again later.";
                return u;
            }
            body = read(c.getInputStream());
        } finally {
            c.disconnect();
        }

        JSONObject release = new JSONObject(body);
        u.tag = release.optString("tag_name", "");
        u.releaseUrl = release.optString("html_url", "https://github.com/" + REPO + "/releases/latest");
        u.skipped = u.tag.equals(prefs(context).getString(PREF_SKIPPED, ""));

        JSONArray assets = release.optJSONArray("assets");
        Pattern wanted = Pattern.compile(app.assetPattern);
        JSONObject chosen = null;
        String chosenName = null;
        for (int i = 0; assets != null && i < assets.length(); i++) {
            JSONObject a = assets.getJSONObject(i);
            String name = a.optString("name");
            if (!wanted.matcher(name).find()) continue;
            // Prefer the current single-APK name over legacy -ROOT/-NONROOT assets.
            boolean legacyVariant = name.endsWith("-ROOT.apk") || name.endsWith("-NONROOT.apk");
            if (chosen == null || (chosenName != null
                    && (chosenName.endsWith("-ROOT.apk") || chosenName.endsWith("-NONROOT.apk"))
                    && !legacyVariant)) {
                chosen = a;
                chosenName = name;
            }
            if (!legacyVariant) break;
        }
        if (chosen != null) {
            u.assetName = chosenName;
            u.assetUrl = chosen.optString("browser_download_url");
            u.assetSize = chosen.optLong("size");
        }
        if (u.assetName == null) {
            u.error = "The latest release has no " + app.name + " build.";
            return u;
        }
        String[] assetVersions = assetVersions(u.assetName);
        if (assetVersions == null) {
            u.error = "Could not read the version of " + u.assetName + ".";
            return u;
        }
        u.remoteVersion = assetVersions[0];
        u.remotePatches = assetVersions[1];

        u.installedVersion = installedVersion(context);
        u.installedPatches = installedPatchesVersion();

        int cmp = compareNumbers(u.remoteVersion, u.installedVersion);
        u.newer = cmp > 0
                || (cmp == 0 && !u.remotePatches.isEmpty() && !u.installedPatches.isEmpty()
                && comparePatches(u.remotePatches, u.installedPatches) > 0);
        return u;
    }

    // ---------------------------------------------------------------------------------------
    // Dialogs
    // ---------------------------------------------------------------------------------------

    private static AlertDialog showUpdateDialog(final Activity activity, final Update u) {
        if (activity.isFinishing()) return null;

        SpannableStringBuilder msg = new SpannableStringBuilder();
        msg.append("A new build of ").append(u.app.name).append(" is available.\n\n")
                .append("New: ").append(u.remoteVersion);
        if (!u.remotePatches.isEmpty()) msg.append(" (patches ").append(u.remotePatches).append(")");
        msg.append("\nInstalled: ").append(u.installedVersion);
        if (!u.installedPatches.isEmpty()) msg.append(" (patches ").append(u.installedPatches).append(")");
        if (u.assetSize > 0) {
            msg.append("\n\nDownload size: ").append(String.valueOf(u.assetSize / (1024 * 1024))).append(" MB");
        }
        msg.append("\n\nThis build is signed with the Yudharn build keystore; install updates directly over it.");
        appendReleaseLink(activity, msg, u.releaseUrl);

        AlertDialog.Builder b = new AlertDialog.Builder(activity)
                .setTitle("Update available")
                .setMessage(msg)
                .setNegativeButton("Later", null)
                .setNeutralButton("Skip this version", new DialogInterface.OnClickListener() {
                    @Override
                    public void onClick(DialogInterface d, int w) {
                        prefs(activity).edit().putString(PREF_SKIPPED, u.tag).apply();
                    }
                })
                .setPositiveButton(u.assetUrl != null ? "Download" : "Open release", new DialogInterface.OnClickListener() {
                    @Override
                    public void onClick(DialogInterface d, int w) {
                        if (u.assetUrl != null) {
                            download(activity, u);
                        } else {
                            open(activity, u.releaseUrl);
                        }
                    }
                });
        return linkify(b.show());
    }

    private static AlertDialog showUpToDateDialog(Activity activity, Update u) {
        StringBuilder s = new StringBuilder("You have the newest build of ").append(u.app.name)
                .append(".\n\nInstalled: ").append(u.installedVersion);
        if (!u.installedPatches.isEmpty()) s.append(" (patches ").append(u.installedPatches).append(")");
        s.append("\nLatest release: ").append(u.remoteVersion);
        if (!u.remotePatches.isEmpty()) s.append(" (patches ").append(u.remotePatches).append(")");
        return showInfoDialog(activity, "No update available", s.toString(), u.releaseUrl);
    }

    private static AlertDialog showInfoDialog(Activity activity, String title, String text, String releaseUrl) {
        SpannableStringBuilder msg = new SpannableStringBuilder(text);
        appendReleaseLink(activity, msg,
                releaseUrl != null ? releaseUrl : "https://github.com/" + REPO + "/releases/latest");
        return linkify(new AlertDialog.Builder(activity)
                .setTitle(title)
                .setMessage(msg)
                .setPositiveButton(android.R.string.ok, null)
                .show());
    }

    private static void appendReleaseLink(final Activity activity, SpannableStringBuilder msg, final String url) {
        msg.append("\n\nRelease notes: ");
        int start = msg.length();
        msg.append("github.com/").append(REPO);
        msg.setSpan(new ClickableSpan() {
            @Override
            public void onClick(View widget) {
                open(activity, url);
            }
        }, start, msg.length(), Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
    }

    private static AlertDialog linkify(AlertDialog dialog) {
        TextView message = (TextView) dialog.findViewById(android.R.id.message);
        if (message != null) message.setMovementMethod(LinkMovementMethod.getInstance());
        return dialog;
    }

    /** Downloads with the system download manager: one stream, with a notification that opens the installer. */
    private static void download(Activity activity, Update u) {
        try {
            DownloadManager dm = (DownloadManager) activity.getSystemService(Context.DOWNLOAD_SERVICE);
            DownloadManager.Request r = new DownloadManager.Request(Uri.parse(u.assetUrl))
                    .setTitle(u.assetName)
                    .setDescription(u.app.name + " update")
                    .setMimeType("application/vnd.android.package-archive")
                    .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                    .setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, u.assetName);
            dm.enqueue(r);
            Toast.makeText(activity, "Downloading " + u.assetName + ". Tap the notification when it's done to install.",
                    Toast.LENGTH_LONG).show();
        } catch (Throwable t) {
            Log.w(TAG, "Download manager failed, opening the browser", t);
            open(activity, u.assetUrl);
        }
    }

    private static void open(Activity activity, String url) {
        try {
            activity.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url))
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
        } catch (Throwable t) {
            Log.w(TAG, "Cannot open " + url, t);
        }
    }

    // ---------------------------------------------------------------------------------------
    // Settings row: "Check for updates" above MovieBox's privacy row
    // ---------------------------------------------------------------------------------------

    private static final class RowGraft {
        private static final String LISTENER_INFO_FIELD = "mListenerInfo";
        private static final String CLICK_LISTENER_FIELD = "mOnClickListener";
        private static final String UNSAFE_CLASS = "sun.misc.Unsafe";
        private static final String UNSAFE_INSTANCE = "theUnsafe";
        private static final String UNSAFE_ALLOCATOR = "allocateInstance";

        private final Activity activity;
        private final Config config;
        private Object insertedItem;
        private boolean insertPending;
        private boolean warnedMissing;
        private View graftedView;
        private View.OnClickListener replacedListener;

        RowGraft(Activity activity, Config config) {
            this.activity = activity;
            this.config = config;
        }

        void place() {
            View recycler = activity.findViewById(config.listId);
            if (recycler == null) return;
            Object adapter = invokeNoArg(recycler, "getAdapter");
            if (adapter == null) return;
            List<?> items = getItems(adapter);
            if (items == null) return;

            int index = -1;
            for (int i = 0; i < items.size(); i++) {
                if (items.get(i) == insertedItem) {
                    index = i;
                    break;
                }
            }
            if (index < 0) {
                insertedItem = null;
                insertBeforePrivacyRow(recycler, adapter, items);
                return;
            }
            View row = rowAt(recycler, adapter, index);
            if (row != null) graft(row);
        }

        private void insertBeforePrivacyRow(final View recycler, final Object adapter, List<?> items) {
            if (insertPending) return;
            String privacyTitle;
            try {
                privacyTitle = activity.getString(config.privacyTitleId);
            } catch (Throwable t) {
                Log.w(TAG, "privacy row title not read", t);
                return;
            }
            int position = -1;
            Object privacyItem = null;
            for (int i = 0; i < items.size(); i++) {
                Object item = items.get(i);
                if (showsTitle(item, privacyTitle, config.privacyTitleId)) {
                    position = i;
                    privacyItem = item;
                    break;
                }
            }
            if (position < 0) {
                if (!warnedMissing) {
                    warnedMissing = true;
                    Log.w(TAG, "settings menu row not placed, no privacy row in the list");
                }
                return;
            }
            Object copy = copyOf(privacyItem);
            if (copy == null) return;
            if (position > 0) copyField(items.get(position - 1), copy, config.itemBackgroundField);
            final Object itemCopy = copy;
            final int insertPosition = position;
            insertPending = true;
            recycler.post(new Runnable() {
                @Override
                public void run() {
                    insertPending = false;
                    if (insert(adapter, insertPosition, itemCopy)) {
                        insertedItem = itemCopy;
                        place();
                    }
                }
            });
        }

        private List<?> getItems(Object adapter) {
            try {
                Method m = adapter.getClass().getMethod("getData");
                m.setAccessible(true);
                Object value = m.invoke(adapter);
                return value instanceof List ? (List<?>) value : null;
            } catch (Throwable t) {
                Log.w(TAG, "settings list items not read", t);
                return null;
            }
        }

        private boolean insert(Object adapter, int index, Object item) {
            try {
                Method m = adapter.getClass().getMethod(config.itemInserter, int.class, Object.class);
                m.setAccessible(true);
                m.invoke(adapter, Integer.valueOf(index), item);
                return true;
            } catch (Throwable t) {
                Log.w(TAG, "settings row not inserted", t);
                return false;
            }
        }

        private View rowAt(View recycler, Object adapter, int index) {
            try {
                Method countMethod = adapter.getClass().getMethod(config.headerCountGetter);
                countMethod.setAccessible(true);
                Object countValue = countMethod.invoke(adapter);
                int headerCount = countValue instanceof Integer ? ((Integer) countValue).intValue() : 0;
                Method lookup = recycler.getClass().getMethod("findViewHolderForAdapterPosition", int.class);
                lookup.setAccessible(true);
                Object holder = lookup.invoke(recycler, Integer.valueOf(index + headerCount));
                if (holder == null) return null;
                Field itemView = holder.getClass().getField("itemView");
                itemView.setAccessible(true);
                Object view = itemView.get(holder);
                return view instanceof View ? (View) view : null;
            } catch (Throwable t) {
                Log.w(TAG, "settings row view not read", t);
                return null;
            }
        }

        private void graft(View row) {
            if (row != graftedView) {
                View.OnClickListener original = clickListenerOf(row);
                if (original == null) {
                    Log.w(TAG, "settings row not grafted, its click listener is unreadable");
                    return;
                }
                restoreGraftedView();
                replacedListener = original;
                graftedView = row;
                row.setOnClickListener(new View.OnClickListener() {
                    @Override
                    public void onClick(View view) {
                        App app = App.of(activity);
                        if (app != null) checkNow(activity, app);
                    }
                });
            }
            TextView title = (TextView) row.findViewById(config.titleId);
            if (title != null && !ROW_TITLE.contentEquals(title.getText())) {
                title.setText(ROW_TITLE);
            }
        }

        private void restoreGraftedView() {
            if (graftedView != null) graftedView.setOnClickListener(replacedListener);
            graftedView = null;
            replacedListener = null;
        }

        private static View.OnClickListener clickListenerOf(View view) {
            try {
                Field info = View.class.getDeclaredField(LISTENER_INFO_FIELD);
                info.setAccessible(true);
                Object listeners = info.get(view);
                if (listeners == null) return null;
                Field click = listeners.getClass().getDeclaredField(CLICK_LISTENER_FIELD);
                click.setAccessible(true);
                Object listener = click.get(listeners);
                return listener instanceof View.OnClickListener ? (View.OnClickListener) listener : null;
            } catch (Throwable t) {
                Log.w(TAG, "settings row click listener not read", t);
                return null;
            }
        }

        private static Object invokeNoArg(Object target, String name) {
            try {
                Method m = target.getClass().getMethod(name);
                m.setAccessible(true);
                return m.invoke(target);
            } catch (Throwable t) {
                Log.w(TAG, "settings list adapter not read", t);
                return null;
            }
        }

        private static Object copyOf(Object item) {
            if (item == null) return null;
            try {
                Field theUnsafe = Class.forName(UNSAFE_CLASS).getDeclaredField(UNSAFE_INSTANCE);
                theUnsafe.setAccessible(true);
                Object unsafe = theUnsafe.get(null);
                Method allocate = unsafe.getClass().getMethod(UNSAFE_ALLOCATOR, Class.class);
                allocate.setAccessible(true);
                Object copy = allocate.invoke(unsafe, item.getClass());
                for (Field field : item.getClass().getDeclaredFields()) {
                    if ((field.getModifiers() & Modifier.STATIC) == 0) {
                        field.setAccessible(true);
                        field.set(copy, field.get(item));
                    }
                }
                return copy;
            } catch (Throwable t) {
                Log.w(TAG, "settings row not copied", t);
                return null;
            }
        }

        private static void copyField(Object from, Object to, String name) {
            if (from == null || to == null || from.getClass() != to.getClass()) return;
            try {
                Field field = from.getClass().getDeclaredField(name);
                field.setAccessible(true);
                field.set(to, field.get(from));
            } catch (Throwable t) {
                Log.w(TAG, "settings row background not matched", t);
            }
        }

        private static boolean showsTitle(Object item, String title, int titleResource) {
            if (item == null) return false;
            for (Field field : item.getClass().getDeclaredFields()) {
                try {
                    field.setAccessible(true);
                    Object value = field.get(item);
                    if (title.equals(value)
                            || (value instanceof Integer && ((Integer) value).intValue() == titleResource)) {
                        return true;
                    }
                } catch (Throwable t) {
                    Log.w(TAG, "settings row field not read", t);
                }
            }
            return false;
        }
    }

    // ---------------------------------------------------------------------------------------
    // Helpers
    // ---------------------------------------------------------------------------------------

    private static SharedPreferences prefs(Context context) {
        return context.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
    }

    /**
     * {app version, patches version} read from a release asset name such as
     * "MovieBox-4.0.03.1020.03-Morphe-1.119.0-dev.1.apk" (older releases used a
     * -ROOT/-NONROOT suffix, which is also accepted), or null when the name does
     * not follow that pattern.
     */
    private static String[] assetVersions(String name) {
        String base = name.endsWith(".apk") ? name.substring(0, name.length() - 4) : name;
        int mi = base.indexOf("-Morphe-");
        if (mi < 0) return null;
        String head = base.substring(0, mi);
        int dash = head.lastIndexOf('-');
        String version = dash >= 0 ? head.substring(dash + 1) : "";
        String patches = base.substring(mi + "-Morphe-".length());
        if (patches.endsWith("-ROOT")) {
            patches = patches.substring(0, patches.length() - "-ROOT".length());
        } else if (patches.endsWith("-NONROOT")) {
            patches = patches.substring(0, patches.length() - "-NONROOT".length());
        }
        if (version.isEmpty() || patches.isEmpty()) return null;
        return new String[]{version, patches};
    }

    private static String installedVersion(Context context) {
        try {
            String v = context.getPackageManager().getPackageInfo(context.getPackageName(), 0).versionName;
            return v == null ? "" : v.split("-", 2)[0];
        } catch (Throwable t) {
            return "";
        }
    }

    private static String installedPatchesVersion() {
        return PATCH_VERSION;
    }

    private static String read(InputStream in) throws Exception {
        try {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            return out.toString("UTF-8");
        } finally {
            in.close();
        }
    }

    private static String stripV(String s) {
        return s.startsWith("v") ? s.substring(1) : s;
    }

    /** Compares dotted numbers such as "4.0.03.1020.03". */
    static int compareNumbers(String a, String b) {
        String[] x = a.split("[^0-9]+");
        String[] y = b.split("[^0-9]+");
        for (int i = 0; i < Math.max(x.length, y.length); i++) {
            long p = i < x.length && !x[i].isEmpty() ? Long.parseLong(x[i]) : 0;
            long q = i < y.length && !y[i].isEmpty() ? Long.parseLong(y[i]) : 0;
            if (p != q) return p < q ? -1 : 1;
        }
        return 0;
    }

    /** Compares patch versions: "1.119.0" is newer than "1.119.0-dev.9", which is newer than "1.119.0-dev.5". */
    static int comparePatches(String a, String b) {
        a = stripV(a);
        b = stripV(b);
        String[] x = a.split("-dev\\.", 2);
        String[] y = b.split("-dev\\.", 2);
        int base = compareNumbers(x[0], y[0]);
        if (base != 0) return base;
        if (x.length == 1 && y.length == 1) return 0;
        if (x.length == 1) return 1;
        if (y.length == 1) return -1;
        return compareNumbers(x[1], y[1]);
    }
}
