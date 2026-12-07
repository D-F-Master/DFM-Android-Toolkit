package com.dfm.probe;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CameraMetadata;
import android.hardware.camera2.CaptureFailure;
import android.hardware.camera2.CaptureRequest;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.ImageFormat;
import android.graphics.Matrix;
import android.graphics.Path;
import android.graphics.Rect;
import android.hardware.input.InputManager;
import android.hardware.usb.UsbDevice;
import android.hardware.usb.UsbManager;
import android.media.Image;
import android.media.ImageReader;
import android.media.MediaMetadataRetriever;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.SystemClock;
import android.provider.Settings;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;
import android.util.Log;
import android.util.Size;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.view.InputDevice;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.io.RandomAccessFile;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.Charset;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Date;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * 常驻服务：监听设备本机 0.0.0.0:21104，等待 PC 主动连入。
 *
 * 二进制帧协议详见 probe与service通讯协议.md：
 *   AA 55 | 帧序(1B) | 长度(2B，低字节在前) | 命令字(1B) | 数据区 | CRC16(低字节在前)
 *   数据区为 UTF-8 JSON，最长 65535 字节。
 *   业务帧（0x00、0x01、0x02）校验通过先回 ACK(0x06)，再发同帧序响应帧（命令字|0x80 或 0xFF）。
 *   CRC 错、数据区不是合法 JSON 对象的帧直接丢弃，不回 ACK，由发送端超时重传。
 */
public class ProbeService extends Service {
    private static final String TAG = "DFMProbe";
    private static final String CHANNEL_ID = "dfm_probe_none"; // IMPORTANCE_NONE：通知不渲染进通知栏（前台服务要求的通知仍存在，服务不崩）；换 ID 才能降级
    private static final String[] OLD_CHANNEL_IDS = {"dfm_probe", "dfm_probe_min"};
    private static final int NOTIFY_ID = 1;
    static final int DEVICE_PORT = 21104;
    private static final int MAX_DATA = 65535;
    private static final Charset UTF8 = Charset.forName("UTF-8");

    private static final int CMD_HEARTBEAT = 0x00;
    private static final int CMD_TTS = 0x01;
    private static final int CMD_DEVICE_INFO = 0x02;
    private static final int CMD_SERIAL_READ = 0x03;
    private static final int CMD_SERIAL_OPEN = 0x04;
    private static final int CMD_SERIAL_SEND = 0x05;
    private static final int CMD_SERIAL_CLOSE = 0x07;
    private static final int CMD_SHELL = 0x08;
    private static final int CMD_SCREENSHOT = 0x09;
    private static final int CMD_CAMERA = 0x0A;
    private static final int CMD_ACCESSIBILITY_SETTINGS = 0x0B;
    private static final int CMD_ACCESSIBILITY_TREE = 0x0C;
    private static final int CMD_ACCESSIBILITY_CLICK = 0x0D;
    private static final int CMD_SCRIPT_IMPORT = 0x0E;
    private static final int CMD_SCRIPT_LIST = 0x0F;
    private static final int CMD_TEXT_OP = 0x15;
    private static final int CMD_SCRIPT_RUN_JS = 0x13;
    private static final int CMD_SCRIPT_STOP = 0x14;
    private static final int CMD_ACK = 0x06;
    private static final int CMD_ERROR = 0xFF;

    /** 串口会话读缓冲上限，超出时丢弃最旧的字节，避免长时间无人读取撑爆内存。 */
    private static final int MAX_SERIAL_BUFFER = 65536;

    /** shell 输出（stdout / stderr 各自）按字节截断的上限，防止响应 JSON 超出单帧 65535。 */
    private static final int MAX_SHELL_OUTPUT = 10000;

    /** 0x0C 组件树序列化的节点数上限，超出后停止展开并置 truncated，防止响应超出单帧 65535。 */
    private static final int MAX_TREE_NODES = 150;

    /** 设备端 JS 脚本引擎（0x0E 解压 / 0x0F 列表 / 0x13 执行 / 0x14 停止，Rhino），懒创建。
     *  旧 JSON 引擎（ScriptEngine / 0x10）已随方案3退役，见 docx/脚本方案3-设备端JS执行设计.md §5。 */
    private JsEngine jsEngine;

    /** 监听状态必须 static：系统每 60 秒把后台服务按 app idle 停掉（ onDestroy ），但进程仍存活；
     *  监听线程挂在 static 字段上即可跨服务生命周期继续 accept，端口不中断。 */
    private static volatile boolean running = false;
    private static volatile ServerSocket serverSocket;
    private volatile TextToSpeech tts;
    /** 设备端只保持一个串口会话，OPEN 会先关闭旧会话。 */
    private volatile SerialSession serialSession;
    /** 仅当本次经 startForegroundService 拉起（系统要求 5 秒内 startForeground）时置 true。 */
    static volatile boolean sWantForeground = false;

    @Override
    public void onCreate() {
        super.onCreate();
        createChannel();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        // START / BOOT_COMPLETED / 看门狗广播都会重发，只有尚未监听时才起线程，避免重复 bind 端口
        if (!running) {
            running = true;
            new Thread(new ListenTask(), "dfm-probe-listener").start();
        }
        // startForegroundService 要求 5 秒内调用 startForeground 否则崩溃；但系统会把前台服务
        // 通知的渠道强制提升到 LOW（实测 IMPORTANCE_NONE 渠道 mOriginalImp=0 仍被提升为 2），
        // appops/权限撤销在 Android 11 也不被通知系统采纳，渠道层无法隐藏。
        // 因此只有经 startForegroundService 拉起时才 startForeground 并立即 stopForeground
        // （通知只闪现毫秒级）；看门狗/广播的静默路径走普通 startService，全程零通知。
        if (sWantForeground) {
            startForeground(NOTIFY_ID, buildNotification());
            stopForeground(true);
            sWantForeground = false;
        }
        // 系统回收进程后自动重建服务；重建时 intent 可能为 null，本服务不读 intent
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        // 系统按 app idle 停掉服务时（约每 60 秒一次）只回收 ServiceRecord，进程仍存活；
        // 不关闭监听线程/端口，服务被停后 21104 继续监听。进程被真正杀死时一切自然回收，
        // 看门狗广播会重新拉起服务与监听线程。
        Log.i(TAG, "service destroyed, listener keeps running on " + DEVICE_PORT);
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    /** 探测本机 21104 是否已在监听；StartReceiver 用来跳过重复拉起，避免通知闪现。 */
    static boolean isListening() {
        Socket probe = new Socket();
        try {
            probe.connect(new InetSocketAddress("127.0.0.1", DEVICE_PORT), 200);
            return true;
        } catch (Exception e) {
            return false;
        } finally {
            try {
                probe.close();
            } catch (Exception ignored) {
            }
        }
    }

    private void createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(
                    CHANNEL_ID, "DFM Probe", NotificationManager.IMPORTANCE_NONE);
            NotificationManager manager =
                    (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
            if (manager != null) {
                manager.createNotificationChannel(channel);
                for (String oldId : OLD_CHANNEL_IDS) {
                    manager.deleteNotificationChannel(oldId);
                }
            }
        }
    }

    private Notification buildNotification() {
        Notification.Builder builder = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);
        return builder
                .setSmallIcon(R.drawable.ic_probe)
                .setContentTitle("DFM Probe")
                .setContentText("监听 21104 端口")
                .setOngoing(true)
                .build();
    }

    private final class ListenTask implements Runnable {
        @Override
        public void run() {
            ServerSocket server = null;
            try {
                server = new ServerSocket();
                server.setReuseAddress(true);
                server.bind(new InetSocketAddress("0.0.0.0", DEVICE_PORT));
                serverSocket = server;
                Log.i(TAG, "listening on 0.0.0.0:" + DEVICE_PORT);
                while (running) {
                    Socket client = server.accept();
                    Log.i(TAG, "client connected: " + client.getRemoteSocketAddress());
                    // 每个连接一个线程：TTS 朗读最长约 90s，不能卡住 accept 循环
                    new Thread(new ConnectionTask(client), "dfm-probe-conn").start();
                }
            } catch (Exception e) {
                Log.e(TAG, "listen failed on port " + DEVICE_PORT + ": " + e);
                running = false;
            } finally {
                // 只清理自己 bind 的 socket：bind 失败时不能抹掉旧监听线程仍持有的 serverSocket
                if (serverSocket == server) {
                    serverSocket = null;
                }
                if (server != null) {
                    try {
                        server.close();
                    } catch (Exception ignored) {
                    }
                }
                Log.i(TAG, "listener stopped");
            }
        }
    }

    private final class ConnectionTask implements Runnable {
        private final Socket socket;
        /** 本连接最近一次已成功处理业务的帧序，用于重传幂等；-1 表示还没有处理过。 */
        private int lastSeq = -1;

        ConnectionTask(Socket socket) {
            this.socket = socket;
        }

        @Override
        public void run() {
            try {
                serve(socket);
            } catch (Exception e) {
                Log.w(TAG, "connection failed: " + e);
            } finally {
                try {
                    socket.close();
                } catch (Exception ignored) {
                }
                Log.i(TAG, "client disconnected");
            }
        }

        private void serve(Socket socket) throws Exception {
            InputStream in = socket.getInputStream();
            OutputStream out = socket.getOutputStream();
            ByteArrayOutputStream acc = new ByteArrayOutputStream();
            byte[] chunk = new byte[256];
            while (running) {
                int n = in.read(chunk);
                if (n < 0) {
                    break;
                }
                acc.write(chunk, 0, n);
                byte[] bytes = acc.toByteArray();
                int consumed = 0;
                boolean quit = false;
                while (true) {
                    int idx = findHeader(bytes, consumed);
                    if (idx < 0) {
                        // 只保留末尾可能是半个帧头的 0xAA，其余全部丢弃
                        int keep = (bytes.length > consumed
                                && (bytes[bytes.length - 1] & 0xFF) == 0xAA) ? 1 : 0;
                        consumed = bytes.length - keep;
                        break;
                    }
                    if (idx + 6 > bytes.length) {
                        // 帧头、帧序、长度(2B)、命令字还没收齐
                        consumed = idx;
                        break;
                    }
                    int seq = bytes[idx + 2] & 0xFF;
                    int len = (bytes[idx + 3] & 0xFF) | ((bytes[idx + 4] & 0xFF) << 8);
                    int cmd = bytes[idx + 5] & 0xFF;
                    int frameLen = 8 + len;
                    if (idx + frameLen > bytes.length) {
                        // 半包：从帧头开始保留，等后续字节
                        consumed = idx;
                        break;
                    }
                    int crcLo = bytes[idx + 6 + len] & 0xFF;
                    int crcHi = bytes[idx + 7 + len] & 0xFF;
                    int expect = crc16(bytes, idx + 2, 4 + len);
                    if ((expect & 0xFF) != crcLo || ((expect >> 8) & 0xFF) != crcHi) {
                        // CRC 错：丢弃并从下一字节重新找帧头，不回 ACK
                        Log.w(TAG, "bad crc, drop frame seq=" + seq);
                        consumed = idx + 1;
                        continue;
                    }
                    byte[] data = new byte[len];
                    System.arraycopy(bytes, idx + 6, data, 0, len);
                    quit = handleFrame(out, seq, cmd, data);
                    consumed = idx + frameLen;
                    if (quit) {
                        break;
                    }
                }
                byte[] rest = new byte[bytes.length - consumed];
                System.arraycopy(bytes, consumed, rest, 0, rest.length);
                acc.reset();
                acc.write(rest, 0, rest.length);
                if (quit) {
                    break;
                }
            }
        }

        /**
         * 处理一条完整业务帧。当前没有命令字要求关闭连接，返回值恒为 false。
         * CRC 正确且结构完整即回 ACK；数据区不是合法 JSON 对象则丢弃、不回 ACK。
         */
        private boolean handleFrame(OutputStream out, int seq, int cmd, byte[] data) throws Exception {
            JSONObject req;
            try {
                req = new JSONObject(new String(data, UTF8));
            } catch (Exception e) {
                Log.w(TAG, "invalid payload json, drop frame without ACK");
                return false;
            }
            if (seq == lastSeq) {
                // 重传帧：只回 ACK，不重复执行业务（尤其 TTS 不能念两遍）
                Log.i(TAG, "duplicate seq=" + seq + ", ACK only");
                sendFrame(out, seq, CMD_ACK, new byte[0]);
                return false;
            }
            lastSeq = seq;
            // 先回 ACK 确认帧已完整收到，避免发送端 200ms 超时重传（业务可能耗时数十秒）
            sendFrame(out, seq, CMD_ACK, new byte[0]);
            boolean unknown = cmd != CMD_HEARTBEAT && cmd != CMD_TTS
                    && cmd != CMD_DEVICE_INFO && cmd != CMD_SERIAL_READ
                    && cmd != CMD_SERIAL_OPEN && cmd != CMD_SERIAL_SEND
                    && cmd != CMD_SERIAL_CLOSE
                    && cmd != CMD_SHELL && cmd != CMD_SCREENSHOT && cmd != CMD_CAMERA
                    && cmd != CMD_ACCESSIBILITY_SETTINGS && cmd != CMD_ACCESSIBILITY_TREE
                    && cmd != CMD_ACCESSIBILITY_CLICK
                    && cmd != CMD_TEXT_OP
                    && cmd != CMD_SCRIPT_IMPORT && cmd != CMD_SCRIPT_LIST
                    && cmd != CMD_SCRIPT_RUN_JS && cmd != CMD_SCRIPT_STOP;
            JSONObject res = execute(cmd, req, unknown);
            int respCmd = unknown ? CMD_ERROR : (cmd | 0x80);
            byte[] respData = res.toString().getBytes(UTF8);
            if (respData.length > MAX_DATA) {
                res = fail(500, "response too large: " + respData.length);
                respData = res.toString().getBytes(UTF8);
            }
            sendFrame(out, seq, respCmd, respData);
            Log.i(TAG, "cmd=0x" + Integer.toHexString(cmd) + " seq=" + seq + " -> " + res);
            return false;
        }
    }

    private JSONObject execute(int cmd, JSONObject req, boolean unknown) throws Exception {
        if (unknown) {
            return fail(400, "unknown cmd: 0x" + Integer.toHexString(cmd));
        }
        if (cmd == CMD_HEARTBEAT) {
            try {
                String version = getPackageManager().getPackageInfo(getPackageName(), 0).versionName;
                if (version == null || version.isEmpty()) {
                    return fail(500, "version unavailable");
                }
                JSONObject data = new JSONObject();
                data.put("version", version);
                return ok(data);
            } catch (Exception e) {
                Log.w(TAG, "version unavailable: " + e);
                return fail(500, "version unavailable: " + e);
            }
        }
        if (cmd == CMD_TTS) {
            Object text = req.opt("text");
            if (!(text instanceof String)) {
                return fail(400, "text must be a string");
            }
            if (((String) text).trim().isEmpty()) {
                return fail(400, "empty text");
            }
            try {
                return speak((String) text);
            } catch (Exception e) {
                Log.w(TAG, "execute failed: " + e);
                return fail(500, "execute failed: " + e);
            }
        }
        if (cmd == CMD_DEVICE_INFO) {
            try {
                return ok(deviceInfo());
            } catch (Exception e) {
                Log.w(TAG, "device info failed: " + e);
                return fail(500, "device info failed: " + e);
            }
        }
        if (cmd == CMD_SERIAL_READ || cmd == CMD_SERIAL_OPEN
                || cmd == CMD_SERIAL_SEND || cmd == CMD_SERIAL_CLOSE) {
            try {
                JSONObject data;
                if (cmd == CMD_SERIAL_OPEN) {
                    data = serialOpen(req);
                } else if (cmd == CMD_SERIAL_SEND) {
                    data = serialSend(req);
                } else if (cmd == CMD_SERIAL_CLOSE) {
                    data = serialClose();
                } else {
                    data = serialRead();
                }
                return ok(data);
            } catch (IllegalArgumentException e) {
                Log.w(TAG, "serial cmd param error: " + e);
                return fail(400, e.getMessage());
            } catch (Exception e) {
                Log.w(TAG, "serial cmd failed: " + e);
                return fail(500, "serial cmd failed: " + e);
            }
        }
        if (cmd == CMD_SHELL || cmd == CMD_SCREENSHOT || cmd == CMD_CAMERA) {
            try {
                JSONObject data;
                if (cmd == CMD_SHELL) {
                    data = shellExec(req);
                } else if (cmd == CMD_SCREENSHOT) {
                    data = takeScreenshot();
                } else {
                    data = takePhoto(req);
                }
                return ok(data);
            } catch (IllegalArgumentException e) {
                Log.w(TAG, "cmd param error: " + e);
                return fail(400, e.getMessage());
            } catch (Exception e) {
                Log.w(TAG, "cmd 0x" + Integer.toHexString(cmd) + " failed: " + e);
                return fail(500, "cmd failed: " + e);
            }
        }
        if (cmd == CMD_ACCESSIBILITY_SETTINGS || cmd == CMD_ACCESSIBILITY_TREE
                || cmd == CMD_ACCESSIBILITY_CLICK) {
            try {
                if (cmd == CMD_ACCESSIBILITY_SETTINGS) {
                    return ok(openAccessibilitySettings());
                }
                if (cmd == CMD_ACCESSIBILITY_CLICK) {
                    return accessibilityClick(req);
                }
                return accessibilityTree();
            } catch (Exception e) {
                Log.w(TAG, "cmd 0x" + Integer.toHexString(cmd) + " failed: " + e);
                return fail(500, "cmd failed: " + e);
            }
        }
        if (cmd == CMD_TEXT_OP) {
            try {
                return textOp(req);
            } catch (IllegalArgumentException e) {
                Log.w(TAG, "text op param error: " + e);
                return fail(400, e.getMessage());
            } catch (Exception e) {
                Log.w(TAG, "text op failed: " + e);
                return fail(500, "text op failed: " + e);
            }
        }
        if (cmd == CMD_SCRIPT_IMPORT || cmd == CMD_SCRIPT_LIST
                || cmd == CMD_SCRIPT_RUN_JS || cmd == CMD_SCRIPT_STOP) {
            try {
                JSONObject data;
                if (cmd == CMD_SCRIPT_IMPORT) {
                    data = scriptImport(req);
                } else if (cmd == CMD_SCRIPT_LIST) {
                    data = scriptList();
                } else if (cmd == CMD_SCRIPT_RUN_JS) {
                    data = scriptRunJs(req);
                } else {
                    data = scriptStopJs();
                }
                return ok(data);
            } catch (IllegalArgumentException e) {
                Log.w(TAG, "script cmd param error: " + e);
                return fail(400, e.getMessage());
            } catch (Exception e) {
                Log.w(TAG, "script cmd 0x" + Integer.toHexString(cmd) + " failed: " + e);
                return fail(500, "script cmd failed: " + e);
            }
        }
        return fail(400, "unknown cmd: 0x" + Integer.toHexString(cmd));
    }

    /** 成功信封，对齐 service 统一返回格式。 */
    private static JSONObject ok(JSONObject data) throws Exception {
        JSONObject res = new JSONObject();
        res.put("code", 200);
        res.put("message", "success");
        res.put("data", data);
        return res;
    }

    /** 失败信封，data 固定为 null。 */
    private static JSONObject fail(int code, String message) throws Exception {
        JSONObject res = new JSONObject();
        res.put("code", code);
        res.put("message", message);
        res.put("data", JSONObject.NULL);
        return res;
    }

    // ===== 脚本包导入 / 列表（0x0E / 0x0F）+ JS 执行（0x13 / 0x14），引擎见 JsEngine =====

    /** CMD_SCRIPT_IMPORT (0x0E)：解压 script_in/ 下 zip 到 script_store/{脚本名}/。
     *  仅接受 JS 脚本包（zip 根含 script.js）；旧 JSON 包（script.json）已随方案3退役。 */
    private JSONObject scriptImport(JSONObject req) throws Exception {
        String zip = req.optString("zip", "").trim();
        return jsEngine().unzip(zip);
    }

    /** CMD_SCRIPT_LIST (0x0F)：列出 script_store/ 下已导入的 JS 脚本。 */
    private JSONObject scriptList() throws Exception {
        return jsEngine().list();
    }

    // ===== JS 脚本执行（0x13 / 0x14，Rhino），方案3 见 docx/脚本方案3-设备端JS执行设计.md =====

    /** JS 脚本引擎懒创建：依赖外部私有目录 / 0x08 shell / 0x0D 无障碍。 */
    private synchronized JsEngine jsEngine() throws Exception {
        if (jsEngine == null) {
            jsEngine = new JsEngine(this);
        }
        return jsEngine;
    }

    /** CMD_SCRIPT_RUN_JS (0x13)：执行 script_store/{script}/script.js。请求 {"script":"名字","repeat":N}。同步返回（与 0x10 对齐）。 */
    private JSONObject scriptRunJs(JSONObject req) throws Exception {
        String name = req.optString("script", req.optString("name", "")).trim();
        int repeat = req.optInt("repeat", 1);
        return jsEngine().run(name, repeat);
    }

    /** CMD_SCRIPT_STOP (0x14)：停止正在执行的 JS 脚本（幂等）。 */
    private JSONObject scriptStopJs() throws Exception {
        return jsEngine().stop();
    }


    /** 以 root 顺序执行多条命令：脚本文本通过 stdin 喂给 "su 0 sh -p"。
     *  每条命令后回显 EXIT:$? 定位失败行；合并 stdout/stderr，超时强杀。
     *  为什么这样写：
     *  - 不能让 ProcessBuilder 直接 exec su：部分设备的 ART forkAndExec 子进程 suid 不生效，
     *    su 拿不到 euid 0，命令降权为应用 uid 运行（实测 RK3568 Android 13）；
     *  - 经 sh 中转 exec su 则 suid 生效，但此设备应用进程 CapBnd=0，su 提权后只有 euid=0
     *    而无任何 capability，且 sh（mksh）启动时会丢弃 euid≠ruid 的 suid 权限，
     *    必须加 -p（特权模式）才保留 euid 0；
     *  - 脚本走 stdin 而不是临时文件：euid=0 无 capability 的进程无法穿越应用
     *    0700 的 filesDir 目录，stdin 则完全避开文件权限问题。 */
    private String runSuScript(String[] cmds, long timeoutMs) throws Exception {
        StringBuilder script = new StringBuilder();
        for (String c : cmds) {
            script.append(c).append("; echo EXIT:$?; ");
        }
        script.append("exit 0");
        ProcessBuilder pb = new ProcessBuilder("sh", "-c", "su 0 sh -p");
        pb.redirectErrorStream(true);
        final Process proc = pb.start();
        // 先写 stdin 并关闭，再启动读取线程等待进程退出（脚本很短，不会塞满管道）
        java.io.OutputStream sin = proc.getOutputStream();
        try {
            sin.write(script.toString().getBytes(UTF8));
        } finally {
            sin.close();
        }
        final boolean[] trunc = new boolean[1];
        final AtomicReference<byte[]> outRef = new AtomicReference<>(new byte[0]);
        Thread reader = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    outRef.set(drainStream(proc.getInputStream(), trunc));
                } catch (Exception ignored) {
                }
            }
        }, "dfm-probe-su-out");
        reader.start();
        if (!proc.waitFor(timeoutMs, TimeUnit.MILLISECONDS)) {
            proc.destroyForcibly();
            reader.join(2000);
            throw new Exception("su script timeout");
        }
        reader.join(2000);
        return new String(outRef.get(), UTF8);
    }

    /** 设备基础信息（0x01）。 */
    private JSONObject deviceInfo() throws Exception {
        JSONObject data = new JSONObject();
        data.put("androidVersion", Build.VERSION.RELEASE);
        data.put("sdk", Build.VERSION.SDK_INT);
        data.put("model", Build.MODEL);
        data.put("manufacturer", Build.MANUFACTURER);
        data.put("device", Build.DEVICE);
        data.put("displayVersion", Build.DISPLAY);
        data.put("sn", getprop("ro.serialno"));
        data.put("buildDate", getprop("ro.build.date"));
        data.put("kernelVersion", kernelVersion());
        data.put("serialPorts", serialPorts());
        data.put("cameras", cameras());
        data.put("peripherals", peripherals());
        return data;
    }

    /** CMD_SERIAL_OPEN (0x04)：按完整参数打开串口，起后台读线程持续把字节写入会话缓冲。 */
    private synchronized JSONObject serialOpen(JSONObject req) throws Exception {
        String serial = req.optString("serial", null);
        if (serial == null || serial.trim().isEmpty()) {
            throw new IllegalArgumentException("serial is required");
        }
        serial = serial.trim();
        int baud = req.optInt("baud", 0);
        if (!isValidBaud(baud)) {
            throw new IllegalArgumentException("baud must be one of: 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600, 1500000, 3000000");
        }
        String parity = req.optString("parity", "none");
        int dataBits = req.optInt("dataBits", 8);
        int stopBits = req.optInt("stopBits", 1);
        String sttyCmd = buildSttyCommand(serial, baud, parity, dataBits, stopBits);
        File port = new File(serial);
        if (!port.exists()) {
            throw new IllegalArgumentException("serial port not found: " + serial);
        }
        shutdownSerialSession();
        Process sttyProc = Runtime.getRuntime().exec(sttyCmd);
        int sttyExit = sttyProc.waitFor();
        if (sttyExit != 0) {
            BufferedReader errReader = new BufferedReader(
                    new InputStreamReader(sttyProc.getErrorStream(), UTF8));
            String errLine = errReader.readLine();
            sttyProc.destroy();
            throw new Exception("stty failed (exit " + sttyExit + "): " +
                    (errLine == null ? "unknown error" : errLine));
        }
        sttyProc.destroy();
        RandomAccessFile raf = new RandomAccessFile(serial, "rw");
        SerialSession session = new SerialSession(serial, baud, parity, dataBits, stopBits, raf);
        session.readerThread = new Thread(new SerialReadTask(session), "dfm-probe-serial-read");
        session.readerThread.start();
        serialSession = session;
        JSONObject data = new JSONObject();
        data.put("serial", serial);
        data.put("baud", baud);
        data.put("parity", parity);
        data.put("dataBits", dataBits);
        data.put("stopBits", stopBits);
        data.put("stty", sttyCmd);
        return data;
    }

    /** CMD_SERIAL_READ (0x03)：取走会话缓冲里的增量字节，Hex/Txt 原样返回，不做帧解析。 */
    private synchronized JSONObject serialRead() throws Exception {
        SerialSession s = serialSession;
        if (s == null) {
            throw new IllegalArgumentException("serial session not opened");
        }
        if (!s.reading) {
            throw new IllegalArgumentException("serial read thread stopped");
        }
        byte[] bytes;
        synchronized (s.lock) {
            bytes = s.buffer.toByteArray();
            s.buffer.reset();
        }
        JSONObject data = new JSONObject();
        data.put("hex", toHex(bytes));
        data.put("text", new String(bytes, UTF8));
        data.put("bytes", bytes.length);
        return data;
    }

    /** CMD_SERIAL_SEND (0x05)：单次写出，或起后台线程按 times / interval 循环写出。 */
    private synchronized JSONObject serialSend(JSONObject req) throws Exception {
        if (req.optBoolean("stop", false)) {
            SerialSession s = serialSession;
            if (s != null) {
                stopSerialLoop(s);
            }
            JSONObject stopped = new JSONObject();
            stopped.put("stopped", s != null);
            return stopped;
        }
        String mode = req.optString("mode", "text");
        if (!"text".equals(mode) && !"hex".equals(mode)) {
            throw new IllegalArgumentException("mode must be text / hex");
        }
        String payload = req.optString("payload", null);
        if (payload == null || payload.isEmpty()) {
            throw new IllegalArgumentException("payload is required");
        }
        byte[] bytes = "hex".equals(mode) ? hexToBytes(payload) : payload.getBytes(UTF8);
        if (bytes.length == 0) {
            throw new IllegalArgumentException("payload is empty");
        }
        int times = req.optInt("times", 1);
        int interval = req.optInt("interval", 500);
        if (times < 0 || times > 10000) {
            throw new IllegalArgumentException("times must be 0..10000 (0 = until stopped)");
        }
        if (interval < 0 || interval > 60000) {
            throw new IllegalArgumentException("interval must be 0..60000ms");
        }
        SerialSession s = serialSession;
        if (s == null) {
            throw new IllegalArgumentException("serial session not opened");
        }
        JSONObject data = new JSONObject();
        data.put("mode", mode);
        data.put("bytes", bytes.length);
        data.put("times", times);
        data.put("interval", interval);
        if (times == 1) {
            s.raf.write(bytes);
            data.put("loop", false);
            return data;
        }
        stopSerialLoop(s);
        s.looping = true;
        s.sendThread = new Thread(new SerialSendTask(s, bytes, times, interval),
                "dfm-probe-serial-send");
        s.sendThread.start();
        data.put("loop", true);
        return data;
    }

    /** CMD_SERIAL_CLOSE (0x07)：停读线程与循环发送线程、关串口、清缓冲。 */
    private synchronized JSONObject serialClose() throws Exception {
        boolean had = serialSession != null;
        shutdownSerialSession();
        JSONObject data = new JSONObject();
        data.put("closed", had);
        return data;
    }

    /** 服务销毁或重新 OPEN 时清理会话；可重复调用。 */
    private synchronized void shutdownSerialSession() {
        SerialSession s = serialSession;
        serialSession = null;
        if (s == null) {
            return;
        }
        s.reading = false;
        stopSerialLoop(s);
        Thread reader = s.readerThread;
        if (reader != null) {
            reader.interrupt();
        }
        try {
            s.raf.close();
        } catch (Exception ignored) {
        }
        synchronized (s.lock) {
            s.buffer.reset();
        }
    }

    private static void stopSerialLoop(SerialSession s) {
        s.looping = false;
        Thread send = s.sendThread;
        if (send != null) {
            send.interrupt();
        }
    }

    /** 读线程写入缓冲；超过上限时丢弃最旧的字节。 */
    private static void appendSerialBytes(SerialSession s, byte[] chunk, int n) {
        synchronized (s.lock) {
            if (s.buffer.size() + n > MAX_SERIAL_BUFFER) {
                byte[] old = s.buffer.toByteArray();
                s.buffer.reset();
                int keep = Math.max(0, MAX_SERIAL_BUFFER - n);
                int drop = old.length - keep;
                if (drop < old.length) {
                    s.buffer.write(old, drop, old.length - drop);
                }
            }
            s.buffer.write(chunk, 0, n);
        }
    }

    /** 拼 stty 命令：端口 / 波特率 / 校验位 / 数据位 / 停止位，静态纯逻辑便于校验。 */
    private static String buildSttyCommand(String serial, int baud, String parity,
                                           int dataBits, int stopBits) {
        if (serial == null || serial.isEmpty() || !serial.matches("[A-Za-z0-9_/.-]+")) {
            throw new IllegalArgumentException("serial must be a plain device path");
        }
        if (!"none".equals(parity) && !"odd".equals(parity) && !"even".equals(parity)) {
            throw new IllegalArgumentException("parity must be none / odd / even");
        }
        if (dataBits < 5 || dataBits > 8) {
            throw new IllegalArgumentException("dataBits must be 5 / 6 / 7 / 8");
        }
        if (stopBits != 1 && stopBits != 2) {
            throw new IllegalArgumentException("stopBits must be 1 / 2");
        }
        StringBuilder cmd = new StringBuilder();
        cmd.append("stty -F ").append(serial).append(' ').append(baud)
                .append(" cs").append(dataBits);
        if ("none".equals(parity)) {
            cmd.append(" -parenb");
        } else if ("odd".equals(parity)) {
            cmd.append(" parenb parodd");
        } else {
            cmd.append(" parenb -parodd");
        }
        cmd.append(stopBits == 2 ? " cstopb" : " -cstopb");
        cmd.append(" raw -echo");
        return cmd.toString();
    }

    /** Hex 字符串转字节；允许空白分隔，奇数位或非法字符明确报错。 */
    private static byte[] hexToBytes(String hex) {
        String cleaned = hex.replaceAll("\\s+", "");
        if (cleaned.isEmpty()) {
            throw new IllegalArgumentException("hex payload is empty");
        }
        if ((cleaned.length() & 1) != 0) {
            throw new IllegalArgumentException("hex payload must have even length");
        }
        byte[] out = new byte[cleaned.length() / 2];
        for (int i = 0; i < out.length; i++) {
            int hi = Character.digit(cleaned.charAt(i * 2), 16);
            int lo = Character.digit(cleaned.charAt(i * 2 + 1), 16);
            if (hi < 0 || lo < 0) {
                throw new IllegalArgumentException("hex payload has invalid digit: "
                        + cleaned.substring(i * 2, i * 2 + 2));
            }
            out[i] = (byte) ((hi << 4) | lo);
        }
        return out;
    }

    private static String toHex(byte[] bytes) {
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < bytes.length; i++) {
            if (i > 0) {
                sb.append(' ');
            }
            sb.append(String.format("%02X", bytes[i]));
        }
        return sb.toString();
    }

    // ===== shell 执行 / 截屏 / 拍照（0x08 / 0x09 / 0x0A）=====

    /** CMD_SHELL (0x08)：PC 下发 shell 命令，设备端执行并回传输出。root=true 时经 su 以 root 运行。 */
    JSONObject shellExec(JSONObject req) throws Exception {
        String command = req.optString("command", null);
        if (command == null || command.trim().isEmpty()) {
            throw new IllegalArgumentException("command is required");
        }
        int timeoutSec = req.optInt("timeout", 30);
        if (timeoutSec < 1 || timeoutSec > 120) {
            throw new IllegalArgumentException("timeout must be 1..120 seconds");
        }
        boolean root = req.optBoolean("root", false);
        // root 模式经 stdin 喂给 "su 0 sh -p"（同 runSuScript：ProcessBuilder 直接 exec su 在部分
        // 设备上 suid 不生效；sh 会丢弃 euid≠ruid 权限，须 -p，详见 runSuScript 注释）
        ProcessBuilder pb = root
                ? new ProcessBuilder("sh", "-c", "su 0 sh -p")
                : new ProcessBuilder("sh", "-c", command);
        pb.redirectErrorStream(false);
        Process proc = pb.start();
        if (root) {
            java.io.OutputStream sin = proc.getOutputStream();
            try {
                sin.write(command.getBytes(UTF8));
            } finally {
                sin.close();
            }
        }
        boolean[] outTrunc = new boolean[1];
        boolean[] errTrunc = new boolean[1];
        AtomicReference<byte[]> outRef = new AtomicReference<>(new byte[0]);
        AtomicReference<byte[]> errRef = new AtomicReference<>(new byte[0]);
        Thread outThread = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    outRef.set(drainStream(proc.getInputStream(), outTrunc));
                } catch (Exception ignored) {
                }
            }
        }, "dfm-probe-shell-out");
        Thread errThread = new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    errRef.set(drainStream(proc.getErrorStream(), errTrunc));
                } catch (Exception ignored) {
                }
            }
        }, "dfm-probe-shell-err");
        outThread.start();
        errThread.start();
        int exit = -1;
        if (proc.waitFor(timeoutSec, TimeUnit.SECONDS)) {
            outThread.join();
            errThread.join();
            exit = proc.exitValue();
        } else {
            // 超时强杀，exit 保留 -1 表示未正常退出
            proc.destroyForcibly();
            outThread.join(2000);
            errThread.join(2000);
        }
        JSONObject data = new JSONObject();
        data.put("stdout", new String(outRef.get(), UTF8));
        data.put("stderr", new String(errRef.get(), UTF8));
        data.put("exit", exit);
        data.put("truncated", outTrunc[0] || errTrunc[0]);
        return data;
    }

    /** 读完整个流并按字节截断；无效 UTF-8 由 String 解码兜底替换。 */
    private static byte[] drainStream(InputStream is, boolean[] truncated) throws IOException {
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        byte[] buf = new byte[4096];
        int n;
        while ((n = is.read(buf)) >= 0) {
            if (bos.size() < MAX_SHELL_OUTPUT) {
                bos.write(buf, 0, Math.min(n, MAX_SHELL_OUTPUT - bos.size()));
            } else {
                truncated[0] = true;
            }
        }
        return bos.toByteArray();
    }

    /** CMD_SCREENSHOT (0x09)：screencap 截屏存应用外部目录。app 直连被拒时回退 su（设备已 root）。 */
    private JSONObject takeScreenshot() throws Exception {
        File dir = ensureFilesDir();
        File out = new File(dir, "shot_"
                + new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date()) + ".png");
        String path = out.getAbsolutePath();
        String via;
        if (runCapture(new String[]{"screencap", "-p", path}, 20000) && out.length() > 0) {
            via = "direct";
        } else {
            out.delete();
            File tmp = new File(dir, "shot_su_"
                    + new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date()) + ".png");
            // 经 stdin-su sh -p 提权（同 runSuScript）；euid=0 无 capability 写不了应用
            // 0700 的 filesDir，先写到 /dev，再由 root 拷进应用外部目录并放开读权限。
            // 部分固件（如高通 msm8953）的 su 只支持 "su <uid> <cmd>" 形式，不支持 -c；
            // 且 /dev 下 root 产物 0644 时普通应用读不了，必须拷到 sdcard 应用目录。
            boolean suOk = runCapture(new String[]{"sh", "-c",
                    "su 0 sh -p -c 'screencap -p /dev/dfm_shot.png && chmod 644 /dev/dfm_shot.png "
                            + "&& cp /dev/dfm_shot.png " + tmp.getAbsolutePath()
                            + " && chmod 666 " + tmp.getAbsolutePath() + "'"}, 20000);
            if (suOk && tmp.length() > 0 && tmp.renameTo(out)) {
                via = "su";
            } else {
                tmp.delete();
                out.delete();
                throw new Exception("screencap failed (direct and su)");
            }
        }
        JSONObject data = new JSONObject();
        data.put("path", path);
        data.put("size", out.length());
        data.put("via", via);
        return data;
    }

    /** 启动截屏进程，静默排干输出防管道堵塞，超时强杀；退出码非 0 视为失败。 */
    private static boolean runCapture(String[] cmd, long timeoutMs) {
        try {
            Process proc = new ProcessBuilder(cmd).start();
            Thread out = new Thread(new Runnable() {
                @Override
                public void run() {
                    try {
                        drainToNothing(proc.getInputStream());
                    } catch (Exception ignored) {
                    }
                }
            });
            Thread err = new Thread(new Runnable() {
                @Override
                public void run() {
                    try {
                        drainToNothing(proc.getErrorStream());
                    } catch (Exception ignored) {
                    }
                }
            });
            out.start();
            err.start();
            if (!proc.waitFor(timeoutMs, TimeUnit.MILLISECONDS)) {
                proc.destroyForcibly();
                return false;
            }
            out.join(1000);
            err.join(1000);
            return proc.exitValue() == 0;
        } catch (Exception e) {
            Log.w(TAG, "capture failed: " + cmd[0] + ": " + e);
            return false;
        }
    }

    private static void drainToNothing(InputStream is) throws IOException {
        byte[] buf = new byte[4096];
        while (is.read(buf) >= 0) {
        }
    }

    /** CMD_CAMERA (0x0A)：camera2 无预览拍照（JPEG）。CAMERA 权限由 PC 端 pm grant 预先授予。 */
    private JSONObject takePhoto(JSONObject req) throws Exception {
        CameraManager cm = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
        if (checkSelfPermission(android.Manifest.permission.CAMERA)
                != PackageManager.PERMISSION_GRANTED) {
            return fail(500, "camera permission not granted (PC: pm grant com.dfm.probe android.permission.CAMERA)");
        }
        String cameraId = pickCamera(cm, req.optString("cameraId", null));
        Size[] sizes = cm.getCameraCharacteristics(cameraId)
                .get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                .getOutputSizes(ImageFormat.JPEG);
        Size best = sizes[0];
        for (Size s : sizes) {
            if ((long) s.getWidth() * s.getHeight() > (long) best.getWidth() * best.getHeight()) {
                best = s;
            }
        }
        HandlerThread thread = new HandlerThread("dfm-probe-camera");
        thread.start();
        Handler handler = new Handler(thread.getLooper());
        ImageReader reader = ImageReader.newInstance(
                best.getWidth(), best.getHeight(), ImageFormat.JPEG, 1);
        CameraDevice device = null;
        CameraCaptureSession session = null;
        try {
            AtomicReference<CameraDevice> opened = new AtomicReference<>();
            AtomicReference<String> openErr = new AtomicReference<>();
            CountDownLatch openLatch = new CountDownLatch(1);
            cm.openCamera(cameraId, new CameraDevice.StateCallback() {
                @Override
                public void onOpened(CameraDevice camera) {
                    opened.set(camera);
                    openLatch.countDown();
                }

                @Override
                public void onDisconnected(CameraDevice camera) {
                    openErr.compareAndSet(null, "camera disconnected");
                    openLatch.countDown();
                    camera.close();
                }

                @Override
                public void onError(CameraDevice camera, int error) {
                    openErr.compareAndSet(null, "camera open error " + error);
                    openLatch.countDown();
                    camera.close();
                }
            }, handler);
            if (!openLatch.await(5, TimeUnit.SECONDS) || opened.get() == null) {
                throw new Exception(openErr.get() != null ? openErr.get() : "camera open timeout");
            }
            device = opened.get();

            AtomicReference<CameraCaptureSession> conf = new AtomicReference<>();
            AtomicReference<String> confErr = new AtomicReference<>();
            CountDownLatch confLatch = new CountDownLatch(1);
            device.createCaptureSession(Collections.singletonList(reader.getSurface()),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession s) {
                            conf.set(s);
                            confLatch.countDown();
                        }

                        @Override
                        public void onConfigureFailed(CameraCaptureSession s) {
                            confErr.compareAndSet(null, "capture session configure failed");
                            confLatch.countDown();
                        }
                    }, handler);
            if (!confLatch.await(5, TimeUnit.SECONDS) || conf.get() == null) {
                throw new Exception(confErr.get() != null ? confErr.get() : "capture session timeout");
            }
            session = conf.get();

            AtomicReference<Image> imageRef = new AtomicReference<>();
            AtomicReference<String> imgErr = new AtomicReference<>();
            CountDownLatch imgLatch = new CountDownLatch(1);
            reader.setOnImageAvailableListener(new ImageReader.OnImageAvailableListener() {
                @Override
                public void onImageAvailable(ImageReader r) {
                    try {
                        imageRef.compareAndSet(null, r.acquireLatestImage());
                    } catch (Exception e) {
                        imgErr.compareAndSet(null, "acquire image failed: " + e);
                    }
                    imgLatch.countDown();
                }
            }, handler);
            CaptureRequest.Builder rb = device.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE);
            rb.addTarget(reader.getSurface());
            rb.set(CaptureRequest.CONTROL_MODE, CameraMetadata.CONTROL_MODE_AUTO);
            rb.set(CaptureRequest.JPEG_QUALITY, (byte) 95);
            session.capture(rb.build(), new CameraCaptureSession.CaptureCallback() {
                @Override
                public void onCaptureFailed(CameraCaptureSession s, CaptureRequest r, CaptureFailure f) {
                    imgErr.compareAndSet(null, "capture failed, reason " + f.getReason());
                    imgLatch.countDown();
                }
            }, handler);
            if (!imgLatch.await(15, TimeUnit.SECONDS) || imageRef.get() == null) {
                throw new Exception(imgErr.get() != null ? imgErr.get() : "capture timeout");
            }

            Image image = imageRef.get();
            int width = image.getWidth();
            int height = image.getHeight();
            ByteBuffer buf = image.getPlanes()[0].getBuffer();
            byte[] jpeg = new byte[buf.remaining()];
            buf.get(jpeg);
            image.close();
            imageRef.set(null);

            File dir = ensureFilesDir();
            File out = new File(dir, "photo_"
                    + new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date()) + ".jpg");
            FileOutputStream fos = new FileOutputStream(out);
            try {
                fos.write(jpeg);
            } finally {
                fos.close();
            }
            JSONObject data = new JSONObject();
            data.put("path", out.getAbsolutePath());
            data.put("size", jpeg.length);
            data.put("cameraId", cameraId);
            data.put("width", width);
            data.put("height", height);
            return data;
        } finally {
            try {
                if (session != null) {
                    session.close();
                }
            } catch (Exception ignored) {
            }
            try {
                if (device != null) {
                    device.close();
                }
            } catch (Exception ignored) {
            }
            try {
                reader.close();
            } catch (Exception ignored) {
            }
            thread.quitSafely();
        }
    }

    /** 选摄像头：指定 cameraId 必须存在；未指定时默认后置，否则第一个。 */
    private String pickCamera(CameraManager cm, String cameraId) throws Exception {
        String[] ids = cm.getCameraIdList();
        if (ids.length == 0) {
            throw new IllegalStateException("no camera on device");
        }
        if (cameraId != null && !cameraId.trim().isEmpty()) {
            cameraId = cameraId.trim();
            for (String id : ids) {
                if (id.equals(cameraId)) {
                    return id;
                }
            }
            throw new IllegalArgumentException("camera not found: " + cameraId);
        }
        for (String id : ids) {
            Integer facing = cm.getCameraCharacteristics(id).get(CameraCharacteristics.LENS_FACING);
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                return id;
            }
        }
        return ids[0];
    }

    /** 截图 / 照片统一存应用外部私有目录（/sdcard/Android/data/com.dfm.probe/files），PC 端 adb 可读。 */
    private File ensureFilesDir() throws Exception {
        File dir = getExternalFilesDir(null);
        if (dir == null) {
            throw new Exception("external files dir unavailable");
        }
        if (!dir.exists() && !dir.mkdirs()) {
            throw new Exception("cannot create files dir: " + dir);
        }
        return dir;
    }

    /** CMD_ACCESSIBILITY_SETTINGS (0x0B)：无障碍服务未启用时跳转系统设置页，已启用则直接返回不跳页。 */
    private JSONObject openAccessibilitySettings() throws Exception {
        JSONObject data = new JSONObject();
        boolean enabled = DfmAccessibilityService.instance() != null;
        data.put("enabled", enabled);
        if (enabled) {
            Log.i(TAG, "accessibility service already enabled, skip settings page");
            data.put("started", false);
            return data;
        }
        Intent intent = new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        startActivity(intent);
        Log.i(TAG, "accessibility settings page requested");
        data.put("started", true);
        return data;
    }

    /** CMD_ACCESSIBILITY_TREE (0x0C)：返回当前屏幕最顶层应用窗口组件树（需无障碍服务已启用）；未启用时保底拉起设置页并回明确应答。 */
    JSONObject accessibilityTree() throws Exception {
        DfmAccessibilityService svc = DfmAccessibilityService.instance();
        if (svc == null) {
            // 保底：无障碍权限缺失时不只报错，直接把设置页拉到前台，让用户就地启用
            openAccessibilitySettings();
            return fail(500, "accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)");
        }
        AccessibilityNodeInfo root = svc.topWindowRoot();
        if (root == null) {
            return fail(500, "no active window for accessibility");
        }
        AtomicInteger count = new AtomicInteger(0);
        JSONObject rootNode = serializeNode(root, count);
        JSONObject data = new JSONObject();
        CharSequence pkg = root.getPackageName();
        data.put("package", pkg == null ? "" : pkg.toString());
        data.put("nodeCount", Math.min(count.get(), MAX_TREE_NODES));
        data.put("truncated", count.get() > MAX_TREE_NODES);
        data.put("root", rootNode);
        return ok(data);
    }

    /**
     * CMD_ACCESSIBILITY_CLICK (0x0D)：按 id/text/desc 匹配节点并对其执行 ACTION_CLICK（无障碍点击，不依赖坐标）。
     * v2.17 新增可选参数：
     *   withinId — 容器 resource-id：先定位该容器节点，再只在容器子树（含容器自身）内匹配，
     *              应对同屏多处重复 id/text（列表项、弹窗与主界面同名按钮）；容器未找到 → 404。
     *   index    — 第 N 个命中（0=第一个，与旧版取首个一致；负数=倒数第 N 个）；
     *              应答 data 新增 matchCount（命中总数）与 index 回显，便于歧义检测与逐个点击。
     */
    JSONObject accessibilityClick(JSONObject req) throws Exception {
        String id = req.optString("id", "").trim();
        String text = req.optString("text", "").trim();
        String desc = req.optString("desc", "").trim();
        String withinId = req.optString("withinId", "").trim();
        if (id.isEmpty() && text.isEmpty() && desc.isEmpty()) {
            return fail(400, "id/text/desc 至少填一项");
        }
        if (id.length() > 200 || text.length() > 200 || desc.length() > 200 || withinId.length() > 200) {
            return fail(400, "id/text/desc/withinId 每项最长 200 字符");
        }
        int index = req.optInt("index", 0);
        // v2.17 dryRun：只定位计数不点击，用于歧义检测/脚本调试
        boolean dryRun = req.optBoolean("dryRun", false);
        DfmAccessibilityService svc = DfmAccessibilityService.instance();
        if (svc == null) {
            // 保底：无障碍权限缺失时直接把设置页拉到前台
            openAccessibilitySettings();
            return fail(500, "accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)");
        }
        AccessibilityNodeInfo root = svc.topWindowRoot();
        if (root == null) {
            return fail(500, "no active window for accessibility");
        }
        AccessibilityNodeInfo scope = root;
        if (!withinId.isEmpty()) {
            scope = findNodeById(root, withinId, new AtomicInteger(0));
            if (scope == null) {
                return fail(404, "withinId 容器未找到（id=" + withinId + "）；请确认容器 resource-id 正确且界面在前台");
            }
        }
        List<AccessibilityNodeInfo> hits = new ArrayList<>();
        collectClickableMatches(scope, id, text, desc, hits,
                new HashSet<String>(), new HashSet<AccessibilityNodeInfo>(), new AtomicInteger(0));
        int matchCount = hits.size();
        if (matchCount == 0 || index >= matchCount || index < -matchCount) {
            for (AccessibilityNodeInfo n : hits) {
                n.recycle();
            }
            StringBuilder cond = new StringBuilder();
            if (!id.isEmpty()) cond.append("id=").append(id).append(' ');
            if (!text.isEmpty()) cond.append("text=").append(text).append(' ');
            if (!desc.isEmpty()) cond.append("desc=").append(desc).append(' ');
            if (!withinId.isEmpty()) cond.append("withinId=").append(withinId);
            if (matchCount == 0) {
                return fail(404, "无障碍树未找到节点（" + cond.toString().trim() + "）；请确认目标界面在前台");
            }
            return fail(404, "命中 " + matchCount + " 个节点，index=" + index
                    + " 超出范围（有效 -" + matchCount + " ~ " + (matchCount - 1) + "）");
        }
        AccessibilityNodeInfo target = hits.get(index >= 0 ? index : matchCount + index);
        if (dryRun) {
            Rect rr = new Rect();
            target.getBoundsInScreen(rr);
            for (AccessibilityNodeInfo n : hits) {
                n.recycle();
            }
            JSONObject dd = new JSONObject();
            dd.put("dryRun", true);
            dd.put("id", id);
            dd.put("text", text);
            dd.put("desc", desc);
            if (!withinId.isEmpty()) {
                dd.put("withinId", withinId);
            }
            dd.put("index", index);
            dd.put("matchCount", matchCount);
            dd.put("targetBounds", rr.left + "," + rr.top + "," + rr.right + "," + rr.bottom);
            return ok(dd);
        }
        for (AccessibilityNodeInfo n : hits) {
            if (n != target) {
                n.recycle();
            }
        }
        boolean clicked = target.performAction(AccessibilityNodeInfo.ACTION_CLICK);
        if (!clicked) {
            // 节点存在但不可点击（如纯展示 TextView）：无障碍手势在屏幕坐标中心派发点击兜底（API 24+，无需 root）
            Rect r = new Rect();
            target.getBoundsInScreen(r);
            float cx = (r.left + r.right) / 2f;
            float cy = (r.top + r.bottom) / 2f;
            clicked = svc.dispatchTap(cx, cy);
            if (!clicked) {
                return fail(500, "节点不支持 ACTION_CLICK 且手势派发失败（clickable=false, dispatchGesture=false）");
            }
        }
        JSONObject data = new JSONObject();
        data.put("clicked", clicked);
        data.put("id", id);
        data.put("text", text);
        data.put("desc", desc);
        if (!withinId.isEmpty()) {
            data.put("withinId", withinId);
        }
        data.put("index", index);
        data.put("matchCount", matchCount);
        return ok(data);
    }

    /**
     * 文本操作（0x15 text_op，v2.21）：对当前焦点输入框执行无障碍文本操作。
     * 纯 keyevent 无法合成 Shift/Ctrl（Android 9/11 的 input 无 keycombination），
     * 选区类操作（全选/复制/剪切）只能走无障碍 ACTION_SET_SELECTION + COPY/CUT/PASTE。
     * 请求 {"op":"clear|selectAll|copy|cut|paste|moveHome|moveEnd|backspace|deleteEnter|deleteAll",
     *       "maxBackspace":300(可选，backspace/deleteAll 的字符上限),
     *       "text":"..."(insert/insertHome/insertEnd 的插入内容)}。
     * 返回 data {op, applied, textLength[, text]}。
     */
    JSONObject textOp(JSONObject req) throws Exception {
        String op = req.optString("op", "").trim();
        if (op.isEmpty()) {
            return fail(400, "op 必填（clear/selectAll/copy/cut/paste/moveHome/moveEnd/backspace/deleteEnter/deleteAll/insert/insertHome/insertEnd）");
        }
        DfmAccessibilityService svc = DfmAccessibilityService.instance();
        if (svc == null) {
            openAccessibilitySettings();
            return fail(500, "accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)");
        }
        AccessibilityNodeInfo focus = svc.findInputFocus();
        if (focus == null) {
            // 部分输入框不回报 FOCUS_INPUT：从活动窗口找可编辑节点
            AccessibilityNodeInfo root = svc.topWindowRoot();
            focus = findEditableNode(root, new AtomicInteger(0));
        }
        if (focus == null) {
            return fail(404, "无焦点输入框（请先点击输入框获得焦点）");
        }
        try {
            return applyTextOp(svc, focus, req, op);
        } finally {
            focus.recycle();
        }
    }

    /** 在无障碍树中找第一个可编辑节点（textOp 的焦点兜底查找）。 */
    private AccessibilityNodeInfo findEditableNode(AccessibilityNodeInfo node, AtomicInteger guard) {
        if (node == null) {
            return null;
        }
        if (guard.incrementAndGet() > MAX_TREE_NODES) {
            return null;
        }
        if (node.isEditable()) {
            return node;
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) {
                continue;
            }
            AccessibilityNodeInfo hit = findEditableNode(child, guard);
            if (hit != null) {
                if (hit != child) {
                    child.recycle();
                }
                return hit;
            }
            child.recycle();
        }
        return null;
    }

    /**
     * 执行具体文本操作。focus 可重入读取文本；每次 SET_SELECTION 后重取节点
     * 状态（CUT/PASTE 后节点内容即时刷新，部分实现不回报 textLength 变化）。
     */
    private JSONObject applyTextOp(DfmAccessibilityService svc, AccessibilityNodeInfo focus,
                                   JSONObject req, String op) throws Exception {
        int maxBackspace = req.optInt("maxBackspace", 300);
        String text = req.optString("text", "");
        JSONObject data = new JSONObject();
        data.put("op", op);
        boolean applied = false;
        CharSequence cs = focus.getText();
        int len = cs == null ? 0 : cs.length();

        if (op.equals("moveHome") || op.equals("moveEnd")) {
            // 移动光标：SET_SELECTION(光标位置, 同位置) 不产生选区
            int pos = op.equals("moveHome") ? 0 : len;
            applied = focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION,
                    selectionArgs(pos, pos));
        } else if (op.equals("selectAll")) {
            applied = len > 0 && focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION,
                    selectionArgs(0, len));
        } else if (op.equals("copy") || op.equals("cut")) {
            // 无选区时默认全选（对齐「复制」的直觉语义）；先 SET_SELECTION 再 COPY/CUT
            if (len > 0) {
                focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selectionArgs(0, len));
            }
            applied = focus.performAction(op.equals("copy")
                    ? AccessibilityNodeInfo.ACTION_COPY : AccessibilityNodeInfo.ACTION_CUT);
        } else if (op.equals("paste")) {
            ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
            if (cm == null || cm.getPrimaryClip() == null || cm.getPrimaryClip().getItemCount() == 0) {
                return fail(404, "剪贴板为空");
            }
            applied = focus.performAction(AccessibilityNodeInfo.ACTION_PASTE);
        } else if (op.equals("moveHome") || op.equals("moveEnd")) {
            // unreachable: move 已在上方处理（此处防重复分支，保留编译安全）
        } else if (op.equals("clear")) {
            // 首选 SET_SELECTION+逐字符 CUT（不覆盖输入过滤）；输入框不支持时
            // fallback SET_TEXT("")（绕过 IME 但兼容性最好，实测 ztl 自定义框只有这条路通）
            for (int i = 0; i < maxBackspace; i++) {
                cs = focus.getText();
                int cur = cs == null ? 0 : cs.length();
                if (cur <= 0) {
                    break;
                }
                if (!focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selectionArgs(cur - 1, cur))) {
                    break;
                }
                if (!focus.performAction(AccessibilityNodeInfo.ACTION_CUT)) {
                    break;
                }
                applied = true;
            }
            cs = focus.getText();
            if (cs != null && cs.length() > 0) {
                Bundle st = new Bundle();
                st.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, "");
                applied = focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, st);
            }
            cs = focus.getText();
            len = cs == null ? 0 : cs.length();
        } else if (op.equals("backspace")) {
            // 光标前删一个字符：SET_SELECTION(cursor-1, cursor)+CUT，失败 fallback
            // SET_TEXT 重写「去掉光标前一个字符」的全文（读到的 text 就是全文，光标未知时删末字符）
            Bundle sel = currentSelection(focus);
            int cursor = sel.getInt("ACTION_ARGUMENT_SELECTION_END_INT", len);
            if (cursor <= 0 || cursor > len) {
                cursor = len;
            }
            if (len <= 0 || cursor <= 0) {
                data.put("applied", false);
                data.put("textLength", len);
                data.put("text", cs == null ? "" : cs.toString());
                return ok(data);
            }
            applied = focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selectionArgs(cursor - 1, cursor))
                    && focus.performAction(AccessibilityNodeInfo.ACTION_CUT);
            cs = focus.getText();
            if (cs != null && cs.length() == len) {
                String remain = cs.toString();
                Bundle st = new Bundle();
                st.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                        remain.substring(0, Math.max(0, cursor - 1)) + remain.substring(cursor));
                applied = focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, st);
            }
        } else if (op.equals("deleteEnter") || op.equals("deleteAll")) {
            // 删光标前一行（遇换行停） / 删光标前全部文本（逐字符 CUT）
            Bundle sel = currentSelection(focus);
            int cursor = sel.getInt("ACTION_ARGUMENT_SELECTION_END_INT", len);
            for (int i = 0; i < maxBackspace; i++) {
                cs = focus.getText();
                len = cs == null ? 0 : cs.length();
                if (cursor > len) {
                    cursor = len;
                }
                if (cursor <= 0) {
                    break;
                }
                char prev = cs.charAt(cursor - 1);
                if (!focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selectionArgs(cursor - 1, cursor))) {
                    break;
                }
                if (!focus.performAction(AccessibilityNodeInfo.ACTION_CUT)) {
                    break;
                }
                applied = true;
                cursor--;
                if (op.equals("deleteEnter") && prev == '\n') {
                    break;
                }
            }
            // CUT 全程无效时 fallback SET_TEXT 一次性重写
            cs = focus.getText();
            if (cs != null && cs.length() > 0) {
                int cutTo;
                if (op.equals("deleteAll")) {
                    cutTo = 0;
                } else {
                    // deleteEnter：无法感知换行位置时保守删光标前一字符
                    cutTo = Math.max(0, cursor - 1);
                }
                String remain = cs.toString();
                if (cutTo <= remain.length()) {
                    Bundle st = new Bundle();
                    st.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                            remain.substring(cutTo));
                    applied = focus.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, st);
                }
            }
        } else if (op.equals("insert") || op.equals("insertHome") || op.equals("insertEnd")) {
            // 在光标处 / 行首 / 行尾插入文本：改选区到插入点后 ACTION_PASTE 剪贴板内容
            if (text.isEmpty()) {
                throw new IllegalArgumentException("insert 操作需填写 text");
            }
            ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
            ClipData old = cm == null ? null : cm.getPrimaryClip();
            CharSequence oldText = old == null || old.getItemCount() == 0 ? null : old.getItemAt(0).coerceToText(this);
            cm.setPrimaryClip(ClipData.newPlainText("dfm", text));
            int pos;
            if (op.equals("insertHome")) {
                pos = 0;
            } else if (op.equals("insertEnd")) {
                pos = len;
            } else {
                Bundle sel = currentSelection(focus);
                pos = sel.getInt("ACTION_ARGUMENT_SELECTION_END_INT", len);
            }
            if (pos > len) {
                pos = len;
            }
            if (pos < 0) {
                pos = 0;
            }
            applied = focus.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, selectionArgs(pos, pos))
                    && pasteViaClipboard(cm, text, oldText, focus, pos);
            // 恢复原剪贴板（insert 借用剪贴板通道，不破坏用户原内容）
            restoreClipboard(cm, oldText);
        } else {
            throw new IllegalArgumentException("未知 op: " + op);
        }

        cs = focus.getText();
        int cur = cs == null ? 0 : cs.length();
        data.put("applied", applied);
        data.put("textLength", cur);
        data.put("text", cs == null ? "" : cs.toString());
        if (!applied && !op.equals("clear") && !op.equals("deleteEnter") && !op.equals("deleteAll")) {
            return fail(500, "输入框不支持该操作（" + op + " 的无障碍 ACTION 返回 false）");
        }
        return ok(data);
    }

    /** 构造 ACTION_SET_SELECTION 的位置参数 Bundle。 */
    private static Bundle selectionArgs(int start, int end) {
        Bundle args = new Bundle();
        args.putInt("ACTION_ARGUMENT_SELECTION_START_INT", start);
        args.putInt("ACTION_ARGUMENT_SELECTION_END_INT", end);
        return args;
    }

    /** 读取节点当前选区（performAction 无“读选区”动作；performAction 返回值不携带
     *  选区状态，这里返回“未知选区”标记 bundle，后续读 getInt 的 -1 即代表未知）。 */
    private static Bundle currentSelection(AccessibilityNodeInfo node) {
        Bundle args = new Bundle();
        args.putInt("ACTION_ARGUMENT_SELECTION_START_INT", -1);
        args.putInt("ACTION_ARGUMENT_SELECTION_END_INT", -1);
        return args;
    }

    /**
     * 剪贴板写入需主线程 Handler（部分 ROM 校验，见 JsEngine.inputUnicode 同款处理）：
     * textOp 常由 TCP 线程/JS 引擎线程调用，切主线程 setPrimaryClip 后再 PASTE。
     */
    private boolean pasteViaClipboard(ClipboardManager cm, String text, CharSequence oldText,
                                      AccessibilityNodeInfo focus, int pos) throws Exception {
        if (cm == null) {
            return false;
        }
        final Object[] err = new Object[1];
        final java.util.concurrent.CountDownLatch latch = new java.util.concurrent.CountDownLatch(1);
        new Handler(getMainLooper()).post(() -> {
            try {
                cm.setPrimaryClip(ClipData.newPlainText("dfm", text));
            } catch (Exception e) {
                err[0] = e.getMessage() == null ? e.toString() : e.getMessage();
            } finally {
                latch.countDown();
            }
        });
        latch.await(3000, java.util.concurrent.TimeUnit.MILLISECONDS);
        if (err[0] != null) {
            Log.w(TAG, "textOp paste clipboard write failed: " + err[0]);
            return false;
        }
        return focus.performAction(AccessibilityNodeInfo.ACTION_PASTE);
    }

    /** insert 借用剪贴板后恢复原内容（主线程执行，同 pasteViaClipboard）。 */
    private void restoreClipboard(ClipboardManager cm, CharSequence oldText) {
        if (cm == null) {
            return;
        }
        new Handler(getMainLooper()).post(() -> {
            try {
                if (oldText != null) {
                    cm.setPrimaryClip(ClipData.newPlainText("dfm", oldText));
                } else if (Build.VERSION.SDK_INT >= 28) {
                    cm.clearPrimaryClip();
                } else {
                    cm.setPrimaryClip(ClipData.newPlainText("dfm", ""));
                }
            } catch (Exception e) {
                Log.w(TAG, "restore clipboard failed: " + e);
            }
        });
    }

    /**
     * 深度优先收集全部匹配节点的可点击目标（v2.17 重构，替代旧版「DFS 取首个命中」）：
     * 每个匹配节点解析为可点击目标——自身可点击用自身，否则沿祖先链取最近可点击祖先，
     * 祖先链均不可点击则取命中节点本身（外层按坐标 tap 兜底）；命中节点无 resource-id
     * 但填了 id 时沿用 matchWithAncestorId 祖先组合匹配。按 bounds+viewId 去重并保持
     * 文档序（index 取「第 N 个命中」的顺序依据）；retained 记录已进入结果列表的节点，
     * 遍历回收时跳过，避免重复释放。
     */
    private void collectClickableMatches(AccessibilityNodeInfo node, String id, String text, String desc,
                                         List<AccessibilityNodeInfo> out, HashSet<String> keys,
                                         HashSet<AccessibilityNodeInfo> retained, AtomicInteger guard) {
        if (guard.incrementAndGet() > MAX_TREE_NODES) {
            return;
        }
        AccessibilityNodeInfo hit = null;
        if (nodeMatches(node, id, text, desc)) {
            hit = node;
        } else if (!id.isEmpty()) {
            // 同节点匹配失败但填了 id：祖先组合匹配（id 由带相同 text/desc 的祖先提供）
            hit = matchWithAncestorId(node, id, text, desc);
        }
        if (hit != null) {
            AccessibilityNodeInfo target = resolveClickable(hit);
            // hit 本身未被保留为结果（目标为其祖先）时立即回收；hit==node 由遍历方统一 recycle
            if (hit != target && hit != node) {
                hit.recycle();
            }
            Rect r = new Rect();
            target.getBoundsInScreen(r);
            CharSequence tid = target.getViewIdResourceName();
            String key = r.left + "," + r.top + "," + r.right + "," + r.bottom
                    + "|" + (tid == null ? "" : tid.toString());
            if (keys.add(key)) {
                out.add(target);
                retained.add(target);
            } else if (target != node) {
                // 与已收集目标重复：直接回收（node 自身由遍历方回收）
                target.recycle();
            }
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) {
                continue;
            }
            collectClickableMatches(child, id, text, desc, out, keys, retained, guard);
            if (!retained.contains(child)) {
                child.recycle();
            }
        }
    }

    /** 命中节点 → 可点击目标：自身可点击用自身；否则向上取最近可点击祖先；祖先链均不可点击时返回命中节点本身（外层按坐标 tap 兜底）。 */
    private AccessibilityNodeInfo resolveClickable(AccessibilityNodeInfo hit) {
        if (hit.isClickable()) {
            return hit;
        }
        AccessibilityNodeInfo p = hit.getParent();
        while (p != null) {
            if (p.isClickable()) {
                return p;
            }
            AccessibilityNodeInfo next = p.getParent();
            p.recycle();
            p = next;
        }
        return hit;
    }

    /** 在子树中找第一个 viewId 精确匹配的容器节点（v2.17 withinId 范围限定用）；找不到返回 null。 */
    private AccessibilityNodeInfo findNodeById(AccessibilityNodeInfo node, String id, AtomicInteger guard) {
        if (guard.incrementAndGet() > MAX_TREE_NODES) {
            return null;
        }
        if (id.equals(node.getViewIdResourceName())) {
            return node;
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) {
                continue;
            }
            AccessibilityNodeInfo hit = findNodeById(child, id, guard);
            if (hit != null) {
                if (hit != child) {
                    child.recycle();
                }
                return hit;
            }
            child.recycle();
        }
        return null;
    }

    private boolean nodeMatches(AccessibilityNodeInfo node, String id, String text, String desc) {
        if (!id.isEmpty() && !id.equals(node.getViewIdResourceName())) {
            return false;
        }
        CharSequence t = node.getText();
        if (!text.isEmpty() && (t == null || !globMatch(text, t.toString()))) {
            return false;
        }
        CharSequence d = node.getContentDescription();
        if (!desc.isEmpty() && (d == null || !globMatch(desc, d.toString()))) {
            return false;
        }
        return true;
    }

    /**
     * text/desc 通配符匹配（v2.15）：
     *   *        匹配任意数量任意字符
     *   ?        匹配单个任意字符
     *   [abc]    匹配方括号内任一字符（支持区间 [a-z]，!/^ 开头取反）
     *   {a,b}    匹配花括号内任一选项（选项可含通配符）
     * 不含任何通配符时为精确相等（不再做包含匹配，避免「设置」误点「其他设置」）。
     * 含通配符时按整串匹配（pattern 必须覆盖整个 value，非子串）。
     */
    public static boolean globMatch(String pattern, String value) {
        return globMatchAt(pattern, 0, value, 0);
    }

    private static boolean globMatchAt(String p, int pi, String v, int vi) {
        while (pi < p.length()) {
            char pc = p.charAt(pi);
            if (pc == '*') {
                // 连续 * 合并；尾部 * 直接命中
                int next = pi + 1;
                if (next >= p.length()) {
                    return true;
                }
                for (int k = vi; k <= v.length(); k++) {
                    if (globMatchAt(p, next, v, k)) {
                        return true;
                    }
                }
                return false;
            }
            if (vi >= v.length()) {
                return false;
            }
            char vc = v.charAt(vi);
            if (pc == '?') {
                pi++;
                vi++;
            } else if (pc == '[') {
                int close = p.indexOf(']', pi + 1);
                if (close < 0) {
                    // 未闭合 [ 按字面处理
                    if (pc != vc) return false;
                    pi++;
                    vi++;
                } else {
                    if (!charClassMatch(p, pi + 1, close, vc)) {
                        return false;
                    }
                    pi = close + 1;
                    vi++;
                }
            } else if (pc == '{') {
                int close = matchBrace(p, pi);
                if (close < 0) {
                    if (pc != vc) return false;
                    pi++;
                    vi++;
                } else {
                    // 逐个选项递归匹配剩余串
                    int bodyStart = pi + 1;
                    int depth = 0;
                    int optStart = bodyStart;
                    for (int i = bodyStart; i <= close; i++) {
                        char c = i < close ? p.charAt(i) : ',';
                        if (c == '{') depth++;
                        else if (c == '}') depth--;
                        if ((c == ',' && depth == 0) || i == close) {
                            String opt = p.substring(optStart, i);
                            if (globMatchAt(opt + p.substring(close + 1), 0, v, vi)) {
                                return true;
                            }
                            optStart = i + 1;
                        }
                    }
                    return false;
                }
            } else {
                if (pc != vc) {
                    return false;
                }
                pi++;
                vi++;
            }
        }
        return vi == v.length();
    }

    /** [ ... ] 字符类匹配（pi 指向首字符，end 指向 ']' 下标）；!/^ 开头取反。 */
    private static boolean charClassMatch(String p, int pi, int end, char vc) {
        boolean negate = false;
        int i = pi;
        if (i < end && (p.charAt(i) == '!' || p.charAt(i) == '^')) {
            negate = true;
            i++;
        }
        boolean hit = false;
        while (i < end) {
            if (i + 2 < end && p.charAt(i + 1) == '-') {
                if (vc >= p.charAt(i) && vc <= p.charAt(i + 2)) {
                    hit = true;
                    break;
                }
                i += 3;
            } else {
                if (p.charAt(i) == vc) {
                    hit = true;
                    break;
                }
                i++;
            }
        }
        return negate != hit;
    }

    /** 找与 '{' 配对的 '}' 下标（忽略嵌套内层级越界）；找不到回 -1。 */
    private static int matchBrace(String p, int open) {
        int depth = 0;
        for (int i = open; i < p.length(); i++) {
            char c = p.charAt(i);
            if (c == '{') depth++;
            else if (c == '}') {
                depth--;
                if (depth == 0) {
                    return i;
                }
            }
        }
        return -1;
    }

    /**
     * 祖先增强匹配：命中节点无 resource-id 但步骤同时填了 id 时，
     * 允许 id 由「带相同 text/desc 的祖先」提供（跨节点组合，应对
     * 可点击容器有 id、文本在子节点的布局）。祖先 text/desc 也必须满足条件，
     * 避免 id 与文本跨层拼凑导致误点。
     */
    private AccessibilityNodeInfo matchWithAncestorId(AccessibilityNodeInfo node, String id, String text, String desc) {
        AccessibilityNodeInfo cur = node;
        int depth = 0;
        while (cur != null && depth < 8) {
            AccessibilityNodeInfo parent = cur.getParent();
            depth++;
            if (parent == null) {
                break;
            }
            if (nodeMatches(parent, id, text, desc)) {
                return parent;
            }
            cur = parent;
        }
        return null;
    }

    /** 递归序列化无障碍节点：超过 MAX_TREE_NODES 停止展开（该子树返回 null，不计入 children）。 */
    private JSONObject serializeNode(AccessibilityNodeInfo node, AtomicInteger count) throws Exception {
        if (count.incrementAndGet() > MAX_TREE_NODES) {
            return null;
        }
        JSONObject o = new JSONObject();
        CharSequence cls = node.getClassName();
        o.put("class", cls == null ? "" : cls.toString());
        CharSequence text = node.getText();
        o.put("text", text == null ? "" : text.toString());
        CharSequence desc = node.getContentDescription();
        o.put("desc", desc == null ? "" : desc.toString());
        CharSequence id = node.getViewIdResourceName();
        o.put("id", id == null ? "" : id.toString());
        Rect bounds = new Rect();
        node.getBoundsInScreen(bounds);
        o.put("bounds", bounds.left + "," + bounds.top + "," + bounds.right + "," + bounds.bottom);
        o.put("clickable", node.isClickable());
        o.put("scrollable", node.isScrollable());
        o.put("enabled", node.isEnabled());
        JSONArray children = new JSONArray();
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child == null) {
                continue;
            }
            JSONObject c = serializeNode(child, count);
            if (c != null) {
                children.put(c);
            }
        }
        o.put("children", children);
        return o;
    }

    /** 设备端只保持一个串口会话：OPEN 后常驻，直到 CLOSE 或服务销毁。 */
    private static final class SerialSession {
        final String serial;
        final int baud;
        final String parity;
        final int dataBits;
        final int stopBits;
        final RandomAccessFile raf;
        final ByteArrayOutputStream buffer = new ByteArrayOutputStream();
        final Object lock = new Object();
        volatile boolean reading = true;
        volatile boolean looping = false;
        volatile Thread readerThread;
        volatile Thread sendThread;

        SerialSession(String serial, int baud, String parity, int dataBits,
                      int stopBits, RandomAccessFile raf) {
            this.serial = serial;
            this.baud = baud;
            this.parity = parity;
            this.dataBits = dataBits;
            this.stopBits = stopBits;
            this.raf = raf;
        }
    }

    /** 打开串口后持续读：read() 返回多少就追加多少，不做帧解析。 */
    private final class SerialReadTask implements Runnable {
        private final SerialSession session;

        SerialReadTask(SerialSession session) {
            this.session = session;
        }

        @Override
        public void run() {
            byte[] chunk = new byte[512];
            while (session.reading && running) {
                try {
                    int n = session.raf.read(chunk, 0, chunk.length);
                    if (n > 0) {
                        appendSerialBytes(session, chunk, n);
                    } else {
                        Thread.sleep(10);
                    }
                } catch (Exception e) {
                    Log.w(TAG, "serial read thread stopped: " + e);
                    break;
                }
            }
            session.reading = false;
        }
    }

    /** 循环发送：times=0 表示一直发到 stop / CLOSE。 */
    private final class SerialSendTask implements Runnable {
        private final SerialSession session;
        private final byte[] bytes;
        private final int times;
        private final int interval;

        SerialSendTask(SerialSession session, byte[] bytes, int times, int interval) {
            this.session = session;
            this.bytes = bytes;
            this.times = times;
            this.interval = interval;
        }

        @Override
        public void run() {
            int sent = 0;
            while (session.looping && running && (times == 0 || sent < times)) {
                try {
                    session.raf.write(bytes);
                    sent++;
                    if (interval > 0) {
                        Thread.sleep(interval);
                    }
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    break;
                } catch (Exception e) {
                    Log.w(TAG, "serial send thread stopped: " + e);
                    break;
                }
            }
            session.looping = false;
        }
    }

    /** 检查波特率是否在支持的列表中（对齐 serial-writer 的 baud_speed）。 */
    private static boolean isValidBaud(int baud) {
        return baud == 1200 || baud == 2400 || baud == 4800 || baud == 9600 ||
                baud == 19200 || baud == 38400 || baud == 57600 || baud == 115200 ||
                baud == 230400 || baud == 460800 || baud == 921600 ||
                baud == 1500000 || baud == 3000000;
    }

    /** 读取单个 getprop；不可读时返回 Unknown，不抛异常。 */
    private static String getprop(String key) {
        Process proc = null;
        BufferedReader reader = null;
        try {
            proc = Runtime.getRuntime().exec("getprop " + key);
            reader = new BufferedReader(new InputStreamReader(proc.getInputStream(), UTF8));
            String line = reader.readLine();
            return line == null || line.trim().isEmpty() ? "Unknown" : line.trim();
        } catch (Exception e) {
            Log.w(TAG, "getprop " + key + " failed: " + e);
            return "Unknown";
        } finally {
            if (reader != null) {
                try {
                    reader.close();
                } catch (Exception ignored) {
                }
            }
            if (proc != null) {
                proc.destroy();
            }
        }
    }

    /** /proc/version 首行；不可读时返回 Unknown。 */
    private static String kernelVersion() {
        FileInputStream in = null;
        BufferedReader reader = null;
        try {
            in = new FileInputStream("/proc/version");
            reader = new BufferedReader(new InputStreamReader(in, UTF8));
            String line = reader.readLine();
            return line == null || line.trim().isEmpty() ? "Unknown" : line.trim();
        } catch (Exception e) {
            Log.w(TAG, "kernel version failed: " + e);
            return "Unknown";
        } finally {
            if (reader != null) {
                try {
                    reader.close();
                } catch (Exception ignored) {
                }
            }
            if (in != null) {
                try {
                    in.close();
                } catch (Exception ignored) {
                }
            }
        }
    }

    /** 枚举 /dev 下的串口节点（ttyS* / ttyUSB* / ttyACM*），不可读时返回空数组。 */
    private static JSONArray serialPorts() throws Exception {
        JSONArray arr = new JSONArray();
        File dev = new File("/dev");
        String[] names = dev.list();
        if (names == null) {
            return arr;
        }
        Arrays.sort(names);
        for (String name : names) {
            if (name.startsWith("ttyS") || name.startsWith("ttyUSB") || name.startsWith("ttyACM")) {
                arr.put("/dev/" + name);
            }
        }
        return arr;
    }

    /** 用 CameraManager 枚举摄像头 id、朝向与分辨率；不可用时返回空数组。 */
    private JSONArray cameras() {
        JSONArray arr = new JSONArray();
        try {
            CameraManager manager = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
            if (manager == null) {
                return arr;
            }
            for (String id : manager.getCameraIdList()) {
                JSONObject item = new JSONObject();
                item.put("id", id);
                try {
                    CameraCharacteristics c = manager.getCameraCharacteristics(id);
                    Integer facing = c.get(CameraCharacteristics.LENS_FACING);
                    int f = facing == null ? -1 : facing;
                    item.put("facing", f == CameraCharacteristics.LENS_FACING_FRONT ? "front"
                            : f == CameraCharacteristics.LENS_FACING_BACK ? "back"
                            : f == CameraCharacteristics.LENS_FACING_EXTERNAL ? "external" : "unknown");
                    Size size = c.get(CameraCharacteristics.SENSOR_INFO_PIXEL_ARRAY_SIZE);
                    item.put("resolution", size == null ? "unknown" : size.getWidth() + "x" + size.getHeight());
                } catch (Exception e) {
                    Log.w(TAG, "camera " + id + " characteristics failed: " + e);
                    item.put("facing", "unknown");
                    item.put("resolution", "unknown");
                }
                arr.put(item);
            }
        } catch (Exception e) {
            Log.w(TAG, "camera list failed: " + e);
        }
        return arr;
    }

    /** 枚举输入设备与 USB 设备；不可用时返回空数组。 */
    private JSONArray peripherals() {
        JSONArray arr = new JSONArray();
        try {
            InputManager im = (InputManager) getSystemService(Context.INPUT_SERVICE);
            if (im != null) {
                for (int id : im.getInputDeviceIds()) {
                    InputDevice d = InputDevice.getDevice(id);
                    String name = d == null ? null : d.getName();
                    JSONObject item = new JSONObject();
                    item.put("type", "input");
                    item.put("id", id);
                    item.put("name", name == null ? "unknown" : name);
                    arr.put(item);
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "input devices failed: " + e);
        }
        try {
            UsbManager um = (UsbManager) getSystemService(Context.USB_SERVICE);
            if (um != null) {
                for (UsbDevice u : um.getDeviceList().values()) {
                    String name = u.getProductName();
                    JSONObject item = new JSONObject();
                    item.put("type", "usb");
                    item.put("id", u.getDeviceId());
                    item.put("name", name == null ? u.getDeviceName() : name);
                    item.put("vendorId", u.getVendorId());
                    item.put("productId", u.getProductId());
                    arr.put(item);
                }
            }
        } catch (Exception e) {
            Log.w(TAG, "usb devices failed: " + e);
        }
        return arr;
    }

    private static void sendFrame(OutputStream out, int seq, int cmd, byte[] data) throws Exception {
        if (data.length > MAX_DATA) {
            throw new IllegalArgumentException("frame data too large: " + data.length);
        }
        out.write(buildFrame(seq, cmd, data));
        out.flush();
    }

    private static byte[] buildFrame(int seq, int cmd, byte[] data) {
        byte[] frame = new byte[8 + data.length];
        frame[0] = (byte) 0xAA;
        frame[1] = (byte) 0x55;
        frame[2] = (byte) seq;
        frame[3] = (byte) (data.length & 0xFF);
        frame[4] = (byte) ((data.length >> 8) & 0xFF);
        frame[5] = (byte) cmd;
        System.arraycopy(data, 0, frame, 6, data.length);
        int crc = crc16(frame, 2, 4 + data.length);
        frame[6 + data.length] = (byte) (crc & 0xFF);
        frame[7 + data.length] = (byte) ((crc >> 8) & 0xFF);
        return frame;
    }

    /** CRC16-Modbus，覆盖 seq + len(2B) + cmd + data；结果以低字节在前写入帧尾。 */
    private static int crc16(byte[] b, int off, int len) {
        int crc = 0xFFFF;
        for (int i = off; i < off + len; i++) {
            crc ^= (b[i] & 0xFF);
            for (int j = 0; j < 8; j++) {
                if ((crc & 1) != 0) {
                    crc = (crc >> 1) ^ 0xA001;
                } else {
                    crc >>= 1;
                }
            }
        }
        return crc & 0xFFFF;
    }

    private static int findHeader(byte[] b, int from) {
        for (int i = from; i + 1 < b.length; i++) {
            if ((b[i] & 0xFF) == 0xAA && (b[i + 1] & 0xFF) == 0x55) {
                return i;
            }
        }
        return -1;
    }

    /**
     * 用系统 TTS 朗读 text，读完/失败后返回统一信封（由调用方回给 PC）。
     *
     * TTS 引擎懒初始化：首次调用才创建并同步等待引擎就绪（最多 30 秒，讯飞冷启动实测 ~13 秒），
     * 失败回 code 500，连接保持不断。
     */
    JSONObject speak(String text) throws Exception {
        String t = text.trim();
        final TextToSpeech engine = ensureTts();
        if (engine == null) {
            return fail(500, "tts engine unavailable");
        }
        final CountDownLatch done = new CountDownLatch(1);
        final int[] outcome = {TextToSpeech.ERROR};
        engine.setOnUtteranceProgressListener(new UtteranceProgressListener() {
            @Override
            public void onStart(String utteranceId) {
            }

            @Override
            public void onDone(String utteranceId) {
                outcome[0] = TextToSpeech.SUCCESS;
                done.countDown();
            }

            @Override
            public void onError(String utteranceId) {
                outcome[0] = TextToSpeech.ERROR;
                done.countDown();
            }
        });
        HashMap<String, String> params = new HashMap<>();
        params.put(TextToSpeech.Engine.KEY_PARAM_UTTERANCE_ID, "dfm-probe");
        int queued = engine.speak(t, TextToSpeech.QUEUE_FLUSH, params);
        if (queued != TextToSpeech.SUCCESS) {
            return fail(500, "tts speak rejected: " + queued);
        }
        // 朗读最长等 60 秒，超时按失败处理但不中断连接
        if (!done.await(60, TimeUnit.SECONDS)) {
            return fail(500, "tts timeout");
        }
        if (outcome[0] != TextToSpeech.SUCCESS) {
            return fail(500, "tts engine reported error");
        }
        JSONObject data = new JSONObject();
        data.put("status", "done");
        return ok(data);
    }

    /** 懒初始化 TTS 并等待就绪；失败返回 null（下次请求会重试）。
     *  讯飞引擎冷启动可能要 10 秒以上（实测 ~13s），等待窗口必须放宽。 */
    private synchronized TextToSpeech ensureTts() {
        if (tts != null) {
            return tts;
        }
        final CountDownLatch ready = new CountDownLatch(1);
        final boolean[] ok = {false};
        final TextToSpeech engine;
        try {
            engine = new TextToSpeech(getApplicationContext(), new TextToSpeech.OnInitListener() {
                @Override
                public void onInit(int status) {
                    Log.i(TAG, "tts init status: " + status);
                    ok[0] = status == TextToSpeech.SUCCESS;
                    ready.countDown();
                }
            });
        } catch (Exception e) {
            Log.w(TAG, "tts init failed: " + e);
            return null;
        }
        // 回调可能先于构造返回执行，成功与否只认 ok[]，不碰字段，
        // 避免初始化失败被构造赋值覆盖
        if (!await(ready) || !ok[0]) {
            try {
                engine.shutdown();
            } catch (Exception ignored) {
            }
            return null;
        }
        tts = engine;
        return engine;
    }

    private static boolean await(CountDownLatch latch) {
        try {
            return latch.await(30, TimeUnit.SECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return false;
        }
    }

    private void shutdownTts() {
        TextToSpeech engine = tts;
        tts = null;
        if (engine != null) {
            try {
                engine.stop();
                engine.shutdown();
            } catch (Exception ignored) {
            }
        }
    }
}
