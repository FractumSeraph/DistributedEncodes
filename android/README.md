# Fractum Worker for Android

An Android app that runs the regular worker (`worker_template.py`, the same script every desktop worker runs) with its own FFmpeg build, so tablets and phones can encode natively instead of in a browser tab.

- **Much faster than the browser worker.** Native ARM code with NEON/SVE instead of WebAssembly. No 4 GB memory limit, and sources are streamed from the server like on a PC.
- **Runs in the background** as a foreground service with a notification, with the screen off, and keeps the CPU and Wi-Fi awake while it works.
- **Device-friendly by default.** It works only while charging, only on Wi-Fi (unmetered networks), and pauses above 40 °C battery temperature (resuming 3 °C lower). It also pauses when the battery falls to 20 % and continues at 60 %: encoding can use more power than a charger delivers, and a device that runs empty switches off and usually stays off. All four can be changed in the app. Pausing freezes the encode, and it continues where it stopped.
- **Can work fully automatically.** With *Work automatically* ticked, the app starts when the device boots (and after app updates) and waits in the background, holding no wake lock, until the device is charging on Wi-Fi. Then it encodes by itself, every time it is plugged in. If it stays paused for more than 30 minutes (unplugged in the morning, say), it hands the unfinished work back to the server, so nothing waits half-done for hours, and it takes fresh work the next time.
- **Says why it closed.** If the app ends unexpectedly, the next start shows a report (the error, and what Android recorded about how the app ended) instead of the normal screen, with a button to continue. While that page is open the app still looks for an update, so a fixed version can install itself.
- **Updates itself.** Every change to the app on `main` is built by GitHub Actions and published as a release. The app checks for one every 6 hours on Wi-Fi (or when you tap *Check for app update*). It never installs one while a job is in hand, paused or not: the worker is asked to take no new work, and the update is installed once the current work is finished and uploaded. Android asks you to confirm the first update; on Android 12+ later ones install by themselves. The worker script inside keeps updating itself from the manager as before.
- **Looks like the site,** and shows its live numbers: completed, queued, encoding now, the last 24 hours, the leaderboard with your place on it, and what is being encoded right now.
- **Same rules as every worker.** It updates itself from the manager, uses the same encoding settings, and shows on the dashboard as `<name>-<device>`.

Requirements: a 64-bit ARM device (`arm64-v8a`) running Android 7.0 (API 24) or newer. Encoding at preset 2 is heavy: expect a 10-minute chunk to take hours on a tablet, and run one encode at a time unless the device has many fast cores.

## Using it

1. Install the APK (from the manager's dashboard, `/dl/android`, when the server has one). Android asks to allow installing apps from your browser the first time.
2. Enter your name (shown on the scoreboard) and, if you like, a device name and FractumCoin wallet.
3. Press **Let it keep running in the background** once and allow it. Without this, some manufacturers' battery savers stop the app after a while.
4. Either tick **Work automatically** (it then runs whenever it is charging on Wi-Fi, also after a restart; a small notification stays while it waits), or press **Start** to run it now. The notification shows what it is doing. **Finish & stop** completes the work in hand first (this can take a while). **Stop now** hands it back to the server straight away.

## How it fits together

| Part | What it is |
|---|---|
| `app/src/main/python/android_worker.py` | Loads `worker.py` inside the app (embedded Python, [Chaquopy](https://chaquo.com/chaquopy/)) in *embedded* mode: no `os.execv` self-restart (the driver reloads the script after an update), no keyboard pause menu, and no signal handlers. It also captures the output for the screen and gives FFmpeg its CA bundle. |
| `app/src/main/java/.../WorkerService.kt` | Foreground service: wake lock and Wi-Fi lock, and the charging, Wi-Fi, temperature and battery-level rules (it calls the driver's `pause()` and `resume()`, which freeze FFmpeg just like the keyboard pause on a PC). |
| `app/src/main/java/.../BootReceiver.kt` | With auto-start on, starts the service after boot and after app updates. Android allows a foreground service to be started from these broadcasts. |
| `app/src/main/java/.../MainActivity.kt` | Settings, start/stop buttons, status, and the live log. |
| `ffmpeg/build.sh` | Builds `ffmpeg` and `ffprobe` for arm64. |
| `worker_template.py` (repository root) | Copied into the APK at build time. The app installs it into its files folder, and from then on the worker updates itself from the manager. |

The FFmpeg build:
- **Versions:** FFmpeg 9.1 with SVT-AV1 4.3.0, Opus 1.5.2 and mbedTLS 3.6.4 (for HTTPS).
- **Linking:** everything is linked in except Android's C library.
- **File names:** the binaries are stored as `jniLibs/arm64-v8a/libffmpeg.so` and `libffprobe.so`. Android only lets an app run executables from its native-library folder, and only `lib*.so` files are put there.
- **Certificates:** FFmpeg verifies HTTPS certificates. With mbedTLS it has no system CA store, so `build.sh` patches it to use the file named by `SSL_CERT_FILE` when `-ca_file` is not given. The app points that at Mozilla's CA bundle (from Python's `certifi`).

## Building

Needs a Linux machine with JDK 17+, the Android SDK (platform 35, build-tools 35) and NDK r28 or newer, plus `cmake`, `ninja`, `make`, `pkg-config` and `python3.11`. Chaquopy builds with a Python of the same version as the app's, which is 3.11.

```
cd android
ANDROID_NDK_HOME=$ANDROID_HOME/ndk/<version> ffmpeg/build.sh /tmp/ffbuild   # ~15-30 min, once
echo "sdk.dir=$ANDROID_HOME" > local.properties
./gradlew assembleRelease
# -> app/build/outputs/apk/release/app-release.apk
```

The dashboard offers the app at `/dl/android`, which redirects to the latest GitHub release. To serve your own build instead, copy it next to `manager.py` as `FractumWorker.apk` (or set `ANDROID_APK_FILE` in `config.py`).

**Automatic builds.** `.github/workflows/android.yml` builds the app on every push to `main` that touches `android/`, `worker_template.py` or the workflow, or when started by hand (Actions -> Android app -> Run workflow). It caches the FFmpeg build, which is rebuilt only when `ffmpeg/build.sh` changes. Each run gets versionCode 100 + the run number and versionName `1.2.<versionCode>`. With the signing secrets set, it publishes a release `android-v1.2.<n>` containing `FractumWorker.apk` and `update.json`, marked latest. The app's updater reads `releases/latest/download/update.json`. Without the secrets, the APK is kept only as a workflow artifact.

The secrets (Settings -> Secrets and variables -> Actions): `ANDROID_KEYSTORE_B64` (the keystore file, base64), `ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS` and `ANDROID_KEY_PASSWORD`. **Keep the keystore safe and backed up.** Android installs an update only when it is signed with the same key as the installed app; with a new key, everyone has to uninstall and reinstall.

**Signing locally.** Without the variables below, the release APK is signed with the build machine's debug key. That is fine for testing, but Android installs an update over an installed app only when both are signed with the same key. For releases, make one keystore, keep it safe, and build with:

```
FRACTUM_KEYSTORE=/path/release.jks FRACTUM_KEYSTORE_PASSWORD=... \
FRACTUM_KEY_ALIAS=fractum FRACTUM_KEY_PASSWORD=... ./gradlew assembleRelease
```

Bump `versionCode` in `app/build.gradle.kts` for every release. The worker script inside does not need an app release: the worker updates itself from the manager.

**Testing FFmpeg without a device.** `LINK=static ffmpeg/build.sh /tmp/ffbuild` builds fully static binaries into `/tmp/ffbuild/static`. They run on an x86 PC under `qemu-aarch64-static`, which is how the build was checked: version, encoders, a preset 2 / CRF 57 / 480p encode read over HTTPS, and certificate checks.
