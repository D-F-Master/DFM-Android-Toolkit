import asyncio
import base64
import concurrent.futures
import hashlib
import subprocess
import os
import re
import tempfile
import time
import uuid
from config import logger
from typing import Optional, List
from fastapi import APIRouter, UploadFile, File, Form
from pydantic import BaseModel

from config.queue_config import task_queue
from utils.tool_manager import get_adb_path, get_scrcpy_path, get_data_path  # 导入工具管理器

router = APIRouter(
    prefix="/api",
    tags=["ADB工具"]
)

# 上传文件（adb push）的超时时间（秒），大文件走 USB 也够用
UPLOAD_TIMEOUT = 600


def execute_adb_command(command: str, timeout: int = 5) -> dict:
    """
    执行 ADB 命令

    同步执行ADB命令，请求会等待数据返回
    自动将命令中的 'adb' 替换为内置工具的完整路径，
    确保在打包后也能正常工作。
    
    Args:
        command: ADB 命令字符串
        timeout: 命令超时时间（秒），默认5秒，安装APK等耗时操作需传更长超时
        
    Returns:
        dict: 执行结果
            - success: bool, 是否成功
            - stdout: str, 标准输出
            - stderr: str, 错误输出
            - error: str, 错误信息（失败时）
    """
    logger.info(f"Executing ADB command: {command}")
    try:
        # 获取 adb 工具的完整路径
        adb_path = get_adb_path()
        # 替换命令中的 adb 为完整路径（处理带引号和不带引号的情况）
        command = command.replace('adb ', f'"{adb_path}" ')
        
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout
        )
        if result.returncode != 0:
            logger.warning(f"ADB command failed: {result.stderr or result.stdout}")
            # 失败时也保留 stdout/stderr：部分设备（如高通 msm8953）的复合 shell 命令
            # 退出码非零但输出完整，调用方可据此回退使用 stdout（见 get_device_info）
            return {
                "success": False,
                "error": result.stderr or result.stdout,
                "stdout": result.stdout,
                "stderr": result.stderr
            }
        logger.info(f"ADB command executed successfully")
        return {
            "success": True,
            "stdout": result.stdout,
            "stderr": result.stderr
        }
    except subprocess.TimeoutExpired:
        logger.error(f"ADB command timeout: {command}")
        return {"success": False, "error": "Command timeout", "stderr": ""}
    except Exception as e:
        logger.error(f"ADB command error: {str(e)}")
        return {"success": False, "error": str(e), "stderr": ""}




def _extract_mac(text: str) -> str:
    """从文本中提取第一个 MAC 地址（xx:xx:xx:xx:xx:xx 格式），未找到返回空串"""
    match = re.search(r'([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}', text or "")
    return match.group(0) if match else ""


def _is_valid_mac(mac: str) -> bool:
    """排除 Android 10+ 随机 MAC 和全零 MAC 等无效值"""
    if not mac:
        return False
    return mac not in ("02:00:00:00:00:00", "00:00:00:00:00:00")


def _parse_getprop_output(output: str) -> dict:
    """解析 adb shell getprop 全量输出为 {属性名: 值} 字典"""
    props = {}
    for line in output.splitlines():
        match = re.match(r'\[(.*?)\]: \[(.*?)\]', line)
        if match:
            props[match.group(1)] = match.group(2)
    return props


def _get_mac_via_wifi_toggle(device_id: str) -> str:
    """
    临时开启 WiFi 读取真实 MAC（读取后恢复 WiFi 原状态）

    部分设备（如无 WiFi 开启状态的机顶盒）WiFi 关闭时 wlan0 接口不存在，
    需临时开启 WiFi 等接口出现后读取 MAC，再恢复原状态。
    """
    # 记录 WiFi 原状态
    status_result = execute_adb_command(f"adb -s {device_id} shell dumpsys wifi")
    wifi_was_enabled = "Wi-Fi is enabled" in status_result.get("stdout", "")

    try:
        # 开启 WiFi
        execute_adb_command(f"adb -s {device_id} shell svc wifi enable")

        # 轮询等待 wlan0 接口出现并读取 MAC（最多 20 秒）
        mac = ""
        for _ in range(20):
            time.sleep(1)
            result = execute_adb_command(f"adb -s {device_id} shell ip addr show wlan0")
            if result["success"]:
                mac = _extract_mac(result["stdout"])
                if _is_valid_mac(mac):
                    break
        return mac
    finally:
        # 恢复 WiFi 原状态
        if wifi_was_enabled:
            execute_adb_command(f"adb -s {device_id} shell svc wifi enable")
        else:
            execute_adb_command(f"adb -s {device_id} shell svc wifi disable")


def _get_mac(device_id: str, iface: str) -> str:
    """
    获取指定网卡类型（wlan/eth）的 MAC 地址，按顺序尝试多种方法，
    任一方法成功即返回。

    设备不在线时直接返回 "Unknown"，避免对离线设备反复发送命令。
    wlan 最后会尝试临时开启 WiFi 读取（读后恢复原状态）。
    """
    # 兜底：设备不在线时直接返回，避免反复发送请求
    state_result = execute_adb_command(f"adb -s {device_id} get-state")
    if not state_result.get("success") or state_result.get("stdout", "").strip() != "device":
        logger.warning(f"Device {device_id} not online, skip {iface} MAC fetch")
        return "Unknown"

    if iface == "wlan":
        candidates = [
            f"adb -s {device_id} shell getprop ro.boot.wifimacaddr",
            f"adb -s {device_id} shell cat /sys/class/net/wlan0/address",
            f"adb -s {device_id} shell ip addr show wlan0",
            f"adb -s {device_id} shell dumpsys wifi",
        ]
    else:
        candidates = [
            f"adb -s {device_id} shell getprop ro.boot.ethmacaddr",
            f"adb -s {device_id} shell cat /sys/class/net/eth0/address",
            f"adb -s {device_id} shell ip addr show eth0",
            f"adb -s {device_id} shell ifconfig eth0",
        ]

    for cmd in candidates:
        result = execute_adb_command(cmd)
        if not result["success"]:
            continue
        mac = _extract_mac(result["stdout"])
        if _is_valid_mac(mac):
            logger.info(f"Got {iface} MAC via: {cmd.split('shell ')[-1]}")
            return mac

    # wlan 最后兜底：临时开启 WiFi 读取
    if iface == "wlan":
        mac = _get_mac_via_wifi_toggle(device_id)
        if _is_valid_mac(mac):
            logger.info("Got wlan MAC via: wifi toggle (temporarily enabled wifi)")
            return mac
    return "Unknown"


# 请求模型
class CommandRequest(BaseModel):
    command: str


class DeviceIdRequest(BaseModel):
    deviceId: str


class DeviceIdsRequest(BaseModel):
    deviceIds: List[str]


class AppInfoRequest(BaseModel):
    deviceId: str
    packageName: str


class PackageRequest(BaseModel):
    deviceId: str
    packageName: str
    activity: Optional[str] = None


class ExtractRequest(BaseModel):
    deviceId: str
    packageName: str
    localPath: str


class PathRequest(BaseModel):
    deviceId: str
    path: str


class RenameRequest(BaseModel):
    deviceId: str
    path: str
    newPath: str


class KeycodeRequest(BaseModel):
    deviceId: str
    keycode: int


class FileDownloadRequest(BaseModel):
    deviceId: str
    remotePath: str
    localPath: str


class FileUploadRequest(BaseModel):
    deviceId: str
    remotePath: Optional[str] = "/sdcard/"


class FileReadRequest(BaseModel):
    deviceId: str
    remotePath: str


class BasicKeyRequest(BaseModel):
    deviceId: str
    key: str


class VolumeControlRequest(BaseModel):
    deviceId: str
    action: str  # up, down, mute, unmute
    stream: Optional[str] = "media"  # media, ring, alarm, notification


class VolumeStatusRequest(BaseModel):
    deviceId: str
    stream: Optional[str] = "media"  # media, ring, alarm, notification


class DeviceCommandsRequest(BaseModel):
    deviceIds: List[str]
    command: str


class MonitorRequest(BaseModel):
    deviceId: str


class MonitorRateRequest(BaseModel):
    deviceId: str
    duration: Optional[int] = 1  # 采样时长（秒），限幅 1-5


class ProxySetRequest(BaseModel):
    deviceId: str
    host: str
    port: int


# 获取设备列表
@router.post("/devices")
def get_devices():
    result = execute_adb_command("adb devices -l")
    if result["success"]:
        devices = []
        lines = result["stdout"].split('\n')
        
        for i in range(1, len(lines)):
            line = lines[i].strip()
            if line:
                parts = line.split()
                device_id = parts[0]
                status = parts[1] if len(parts) > 1 else ''
                device_info = {}
                
                # 解析设备信息
                for j in range(1, len(parts)):
                    if ':' in parts[j]:
                        key, value = parts[j].split(':', 1)
                        device_info[key] = value
                
                devices.append({"deviceId": device_id, **device_info, "status": status})
        
        return {"code": 200, "message": "success", "data": devices}
    else:
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}


# 获取设备信息
@router.post("/device/info")
def get_device_info(request: DeviceIdRequest):
    device_id = request.deviceId
    
    # 一次 shell 拿全部属性 + 两块网卡 MAC，避免每条命令各起一次 adb 进程。
    # 设备在线状态由前端用已有的设备列表推导，这里不再额外执行 adb devices。
    props = {}
    wifi_mac = ""
    eth_mac = ""
    props_result = execute_adb_command(
        f'adb -s {device_id} shell "getprop; echo ===MAC===; '
        'cat /sys/class/net/wlan0/address 2>/dev/null; '
        'cat /sys/class/net/eth0/address 2>/dev/null"',
        timeout=10,
    )
    # 兼容部分设备（如高通 msm8953）：SELinux 拒绝读 /sys/class/net/*/address 时，
    # 复合命令末尾的 cat 以非零码结束导致整体退出码非零，但 getprop 输出完整地留在 stdout。
    # 退出码非零但 stdout 有数据且 stderr 为空时，仍信任 stdout 解析。
    props_raw = ""
    if props_result["success"]:
        props_raw = props_result["stdout"]
    elif (props_result.get("stdout") or "").strip() and not (props_result.get("stderr") or "").strip():
        logger.info(
            f"Device {device_id}: props command exited non-zero but stdout has data, "
            "fallback to parsing stdout"
        )
        props_raw = props_result["stdout"]
    if props_raw:
        prop_text, _, mac_text = props_raw.partition("===MAC===")
        props = _parse_getprop_output(prop_text)
        mac_lines = [line.strip() for line in mac_text.splitlines() if line.strip()]
        if len(mac_lines) > 0:
            wifi_mac = mac_lines[0]
        if len(mac_lines) > 1:
            eth_mac = mac_lines[1]

    # 少数设备 sysfs 路径不同：仅当上面读到的 MAC 无效时才回退到原多方法探测链
    if not _is_valid_mac(wifi_mac):
        wifi_mac = _get_mac(device_id, "wlan")
    if not _is_valid_mac(eth_mac):
        eth_mac = _get_mac(device_id, "eth")

    # 获取内核版本
    kernel_result = execute_adb_command(f"adb -s {device_id} shell cat /proc/version")

    # 处理内核版本，只提取关键信息
    kernel_version = "Unknown"
    if kernel_result["success"] and kernel_result["stdout"].strip():
        # 提取 Linux version 4.19.191 和日期 #4 SMP PREEMPT Fri Mar 6 15:26:02 CST 2026
        match = re.search(r'Linux version (\S+).*?(#\d+\s+SMP\s+PREEMPT\s+\w+\s+\w+\s+\d+\s+[\d:]+\s+\w+\s+\d+)', kernel_result["stdout"])
        if match:
            kernel_version = f"{match.group(1)} {match.group(2)}"
        else:
            kernel_version = kernel_result["stdout"].strip()[:100]

    # 处理解锁状态，转换为中文
    unlock_status_map = {
        "green": "已解锁",
        "orange": "已解锁（警告）",
        "yellow": "未锁定",
        "red": "已锁定",
        "unknown": "未知"
    }
    unlock_raw = props.get('ro.boot.verifiedbootstate', 'Unknown')
    unlock_status = unlock_status_map.get(unlock_raw, unlock_raw)

    # SN 兼容：部分厂商固件把 ro.serialno 写死为 "0"（如高通 msm8953），
    # 此时回退到 bootloader 序列号 ro.boot.serialno
    sn = (props.get('ro.serialno') or "").strip()
    if not sn or sn.lower() in ("0", "unknown", "n/a"):
        sn = (props.get('ro.boot.serialno') or "").strip()

    info = {
        "model": props.get('ro.product.model', 'Unknown'),
        "version": props.get('ro.build.version.release', 'Unknown'),
        "manufacturer": props.get('ro.product.manufacturer', 'Unknown'),
        "deviceName": props.get('ro.product.name', 'Unknown'),
        "displayVersion": props.get('ro.build.display.id', 'Unknown'),
        "androidVersion": props.get('ro.build.version.release', 'Unknown'),
        "kernelVersion": kernel_version,
        "buildDate": props.get('ro.build.date', 'Unknown'),
        "codename": props.get('ro.product.device', 'Unknown'),
        "unlockStatus": unlock_status,
        "sn": sn or 'Unknown',
        "wifiMac": wifi_mac,
        "ethMac": eth_mac,
    }
    cert_name, proxy_status, proxy_address = _cert_and_proxy(device_id)
    info["certName"] = cert_name
    info["proxyStatus"] = proxy_status
    info["proxyAddress"] = proxy_address
    
    return {"code": 200, "message": "success", "data": info}


# 获取设备 SN 号
@router.post("/device/sn")
def get_device_sn(request: DeviceIdRequest):
    """
    通过 deviceId 获取设备的 SN 号
    
    执行 adb shell getprop ro.serialno 获取设备序列号。
    """
    device_id = request.deviceId
    result = execute_adb_command(f"adb -s {device_id} shell getprop ro.serialno")
    if result["success"]:
        sn = result["stdout"].strip()
        if sn:
            return {"code": 200, "message": "success", "data": {"sn": sn}}
        return {"code": 500, "message": "未获取到 SN 号", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}


# 断开设备连接
@router.post("/device/disconnect")
def disconnect_device(request: DeviceIdRequest):
    """
    断开指定 ADB 设备的连接
    
    执行 adb disconnect 命令断开与设备的连接。
    
    Args:
        deviceId: 设备 ID（IP:端口 或 序列号）
        
    Returns:
        成功返回 code 200，失败返回错误信息
    """
    device_id = request.deviceId
    logger.info(f"Disconnecting device: {device_id}")

    result = _disconnect_one(device_id)
    if result["success"]:
        logger.info(f"Device disconnected successfully: {device_id}")
        return {"code": 200, "message": "success", "data": None}

    error_msg = result.get("message", "断开失败")
    logger.error(f"Failed to disconnect device {device_id}: {error_msg}")
    return {"code": 500, "message": error_msg, "data": None}


def _disconnect_one(device_id: str) -> dict:
    """
    断开单个设备，返回 {"success": bool, "message": str}

    设备离线（如已断电/重启）时 adb server 可能已将其移出设备列表，
    此时 disconnect 报 no such device，但目标状态（设备不在连接列表中）已达成，视为成功
    """
    result = execute_adb_command(f"adb disconnect {device_id}")
    if result["success"]:
        return {"success": True, "message": (result.get("stdout") or "").strip()}

    check = execute_adb_command("adb devices")
    if check["success"]:
        listed = any(
            line.strip().startswith(device_id)
            for line in check["stdout"].splitlines()
            if line.strip()
        )
        if not listed:
            logger.info(f"Device {device_id} already absent from adb list, treat as disconnected")
            return {"success": True, "message": "already disconnected"}

    return {"success": False, "message": (result.get("error") or "断开失败").strip()}


# 断开全部网络 ADB 连接
@router.post("/device/disconnect/all")
def disconnect_all_devices():
    """
    断开所有通过网络连接的 ADB 设备（deviceId 形如 ip:端口）

    USB 设备为物理连接，无法通过 adb 断开，自动跳过。
    逐台并发执行 adb disconnect，返回每台设备的结果。
    """
    logger.info("Disconnecting all network adb devices")

    devices_result = execute_adb_command("adb devices")
    if not devices_result["success"]:
        error_msg = devices_result.get("error", "获取设备列表失败")
        logger.error(f"Failed to list devices for disconnect-all: {error_msg}")
        return {"code": 500, "message": error_msg, "data": None}

    # 只筛选网络设备（deviceId 含冒号，即 ip:端口），USB 序列号设备跳过
    network_devices = []
    for line in devices_result["stdout"].splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        device_id = line.split()[0]
        if ":" in device_id:
            network_devices.append(device_id)

    if not network_devices:
        return {
            "code": 200,
            "message": "success",
            "data": {"total": 0, "successCount": 0, "failedCount": 0, "results": []},
        }

    def exec_disconnect(device_id: str) -> dict:
        result = _disconnect_one(device_id)
        return {
            "deviceId": device_id,
            "success": result["success"],
            "message": result["message"],
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(20, len(network_devices))) as executor:
        futures = {executor.submit(exec_disconnect, did): did for did in network_devices}
        results = []
        for future in concurrent.futures.as_completed(futures):
            try:
                results.append(future.result())
            except Exception as e:
                results.append({"deviceId": futures[future], "success": False, "message": str(e)})

    # 按 IP 数值排序
    def sort_key(item):
        ip_part = item["deviceId"].split(":")[0]
        try:
            return tuple(map(int, ip_part.split(".")))
        except ValueError:
            return (999, 999, 999, 999)

    results.sort(key=sort_key)
    success_count = sum(1 for r in results if r["success"])

    logger.info(f"Disconnect-all done: {success_count}/{len(results)} succeeded")
    return {
        "code": 200,
        "message": "success",
        "data": {
            "total": len(results),
            "successCount": success_count,
            "failedCount": len(results) - success_count,
            "results": results,
        },
    }


# 执行自定义 ADB 命令
@router.post("/command")
def execute_command(request: CommandRequest):
    if not request.command:
        return {"code": 400, "message": "Command is required", "data": None}
    
    result = execute_adb_command(request.command)
    if result["success"]:
        return {"code": 200, "message": "success", "data": {"stdout": result["stdout"], "stderr": result["stderr"]}}
    else:
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}


# 获取应用列表（仅第三方应用）
@router.post("/device/apps")
def get_apps(request: DeviceIdRequest):
    """
    获取设备中已安装的第三方应用列表
    
    返回包名列表，如需详细信息请使用 /device/app/info 接口
    """
    device_id = request.deviceId
    result = execute_adb_command(f"adb -s {device_id} shell pm list packages -3")
    if result["success"]:
        packages = []
        lines = result["stdout"].split('\n')
        
        for line in lines:
            if line and line.startswith('package:'):
                package_name = line[8:].strip()
                if package_name:
                    packages.append(package_name)
        
        return {"code": 200, "message": "success", "data": packages}
    else:
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}


# 批量获取应用信息（优化版）
@router.post("/device/apps/batch-info")
def get_apps_batch_info(request: DeviceIdRequest):
    """
    批量获取应用基本信息（快速版本）
    
    使用 dumpsys 快速获取所有应用的基本信息，避免逐个拉取 APK。
    适合在应用列表页面快速展示。
    
    Args:
        deviceId: 设备 ID
        
    Returns:
        应用信息列表，包含 packageName, appName, versionName 等
    """
    from utils.app_label_utils import load_label_cache, extract_app_name_from_dumpsys
    
    device_id = request.deviceId
    cache = load_label_cache()
    
    # 获取所有第三方应用包名
    packages_result = execute_adb_command(f"adb -s {device_id} shell pm list packages -3")
    if not packages_result["success"]:
        return {"code": 500, "message": "获取应用列表失败", "data": None}
    
    packages = []
    for line in packages_result["stdout"].split('\n'):
        if line and line.startswith('package:'):
            pkg = line[8:].strip()
            if pkg:
                packages.append(pkg)
    
    # 批量获取应用信息
    apps_info = []
    for package_name in packages:
        try:
            # 从缓存获取 appName
            app_name = cache.get(package_name, package_name)
            
            # 快速获取版本信息（只提取关键行）
            version_result = execute_adb_command(
                f"adb -s {device_id} shell dumpsys package {package_name} | grep -E 'versionName=|versionCode='"
            )
            
            version_name = ""
            version_code = ""
            
            if version_result["success"] and version_result["stdout"]:
                for line in version_result["stdout"].split('\n'):
                    if 'versionName=' in line:
                        version_name = line.split('=', 1)[1].strip() if '=' in line else ""
                    elif 'versionCode=' in line:
                        parts = line.split('=', 1)
                        if len(parts) > 1:
                            version_code = parts[1].split()[0] if parts[1].strip() else ""
            
            apps_info.append({
                "packageName": package_name,
                "appName": app_name,
                "versionName": version_name,
                "versionCode": version_code
            })
            
        except Exception as e:
            # 单个应用失败不影响其他应用
            apps_info.append({
                "packageName": package_name,
                "appName": package_name,
                "versionName": "",
                "versionCode": "",
                "error": str(e)
            })
    
    return {
        "code": 200,
        "message": "success",
        "data": {
            "total": len(apps_info),
            "apps": apps_info
        }
    }


# 获取应用详细信息（名称、版本号等）
@router.post("/device/app/info")
def get_app_info(request: AppInfoRequest):
    """
    获取单个应用的详细信息
    
    优化策略：
    1. 优先从缓存获取 appName
    2. 如果缓存中没有，后台异步获取（先尝试快速方法，再尝试慢速方法）
    3. 立即返回基础信息，不阻塞用户
    
    Args:
        deviceId: 设备 ID
        packageName: 应用包名
        
    Returns:
        应用详细信息，包括 packageName, appName, versionName, versionCode
    """
    import time
    from utils.app_label_utils import (
        load_label_cache,
        background_fetch_app_name,
        extract_app_name_via_shell
    )
    
    start_time = time.time()
    logger.info(f"\n{'='*60}")
    logger.info(f"📱 [API] 获取应用信息")
    logger.info(f"📱 [API] 设备: {request.deviceId}")
    logger.info(f"📦 [API] 包名: {request.packageName}")
    logger.info(f"{'='*60}")
    
    # 1. 尝试从缓存获取 appName
    cache = load_label_cache()
    app_name = cache.get(request.packageName, None)
    
    if app_name:
        logger.info(f"✅ [API] 缓存命中: {request.packageName} -> {app_name}")
    else:
        logger.info(f"❌ [API] 缓存未命中: {request.packageName}")

    # 2. 解析基础信息（version 等）
    logger.info(f"\n🔍 [API] 执行 dumpsys package...")
    cmd_start = time.time()
    result = execute_adb_command(f"adb -s {request.deviceId} shell dumpsys package {request.packageName}")
    cmd_duration = time.time() - cmd_start
    
    if not result["success"]:
        logger.error(f"❌ [API] dumpsys 失败: {result.get('error', 'Unknown error')}")
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}
    
    logger.info(f"✅ [API] dumpsys 成功 (耗时: {cmd_duration:.2f}s)")

    info = {
        "packageName": request.packageName,
        "versionName": "",
        "versionCode": "",
        "appName": app_name if app_name else request.packageName  # 缓存中有就用，否则用包名
    }

    # 3. 从 dumpsys 提取 version 和 appName
    dumpsys_output = result["stdout"]
    for line in dumpsys_output.split('\n'):
        trimmed = line.strip()
        if trimmed.startswith('versionName='):
            info["versionName"] = trimmed.split('=', 1)[1] if '=' in trimmed else ""
        elif trimmed.startswith('versionCode='):
            parts = trimmed.split('=', 1)
            if len(parts) > 1:
                info["versionCode"] = parts[1].split()[0] if parts[1].strip() else ""
    
    logger.info(f"📊 [API] 版本信息: {info['versionName']} ({info['versionCode']})")
    
    # 4. 如果缓存中没有 appName，尝试从 dumpsys 输出中快速提取
    if not app_name:
        logger.info(f"\n🔍 [API] 尝试从 dumpsys 输出中提取应用名...")
        from utils.app_label_utils import extract_app_name_from_dumpsys
        quick_name = extract_app_name_from_dumpsys(dumpsys_output)
        
        if quick_name:
            info["appName"] = quick_name
            # 更新缓存
            cache[request.packageName] = quick_name
            from utils.app_label_utils import save_label_cache
            save_label_cache(cache)
            logger.info(f"✅ [API] 快速提取成功并缓存: {request.packageName} -> {quick_name}")
        else:
            # 快速提取失败，启动后台线程去获取（多层次策略）
            logger.info(f"⚠️ [API] 快速提取失败，启动后台任务...")
            import threading
            thread = threading.Thread(
                target=background_fetch_app_name,
                args=(execute_adb_command, request.deviceId, request.packageName),
                daemon=True
            )
            thread.start()
            logger.info(f"🔄 [API] 后台任务已启动（不会阻塞当前响应）")
    else:
        logger.info(f"✅ [API] 使用缓存中的应用名")

    total_duration = time.time() - start_time
    logger.info(f"\n✅ [API] 响应完成 (总耗时: {total_duration:.2f}s)")
    logger.info(f"📝 [API] 返回数据: packageName={info['packageName']}, appName={info['appName']}")
    logger.info(f"{'='*60}\n")

    return {"code": 200, "message": "success", "data": info}


# 安装应用（支持文件上传）
@router.post("/device/app/install")
async def install_app(
    deviceId: str = Form(..., description="设备ID"),
    apk: UploadFile = File(..., description="APK文件")
):
    import tempfile
    
    # 创建临时文件
    with tempfile.NamedTemporaryFile(delete=False, suffix=".apk") as tmp_file:
        content = await apk.read()
        tmp_file.write(content)
        tmp_path = tmp_file.name
    
    try:
        result = await asyncio.to_thread(execute_adb_command, f'adb -s {deviceId} install -r "{tmp_path}"', timeout=600)
        if result["success"]:
            return {"code": 200, "message": "success", "data": None}
        else:
            return {"code": 500, "message": result.get("error", "Install failed"), "data": None}
    finally:
        # 删除临时文件
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# 批量安装应用（多台设备安装同一个 APK，入队异步执行）
@router.post("/device/app/install/batch")
async def install_app_batch(
    deviceIds: str = Form(..., description="设备ID，多个用逗号分隔"),
    apk: UploadFile = File(..., description="APK文件"),
):
    # 校验设备列表
    device_id_list = [did.strip() for did in deviceIds.split(",") if did.strip()]
    if not device_id_list:
        return {"code": 400, "message": "deviceId 列表不能为空", "data": None}

    # 保存 APK 到临时文件（worker 执行时读取，由系统定期清理）
    with tempfile.NamedTemporaryFile(
        delete=False,
        suffix=".apk",
        prefix=f"batch_install_{uuid.uuid4().hex}_",
    ) as tmp_file:
        content = await apk.read()
        tmp_file.write(content)
        tmp_path = tmp_file.name

    # 逐台设备入队，改用 task_queue.submit_task
    for did in device_id_list:
        task_queue.submit_task(
            execute_adb_command,
            f'adb -s {did} install -r "{tmp_path}"',
            timeout=600,
        )

    return {"code": 200, "message": "批量安装命令已发送", "data": None}

# 卸载应用
@router.post("/device/app/uninstall")
def uninstall_app(request: PackageRequest):
    if not request.packageName:
        return {"code": 400, "message": "Package name is required", "data": None}
    
    result = execute_adb_command(f"adb -s {request.deviceId} uninstall {request.packageName}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Uninstall failed"), "data": None}


# 启动应用
@router.post("/device/app/start")
def start_app(request: PackageRequest):
    if not request.packageName:
        return {"code": 400, "message": "Package name is required", "data": None}
    
    if request.activity:
        cmd = f"adb -s {request.deviceId} shell am start -n {request.packageName}/{request.activity}"
    else:
        cmd = f"adb -s {request.deviceId} shell monkey -p {request.packageName} -c android.intent.category.LAUNCHER 1"
    
    result = execute_adb_command(cmd)
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Start failed"), "data": None}


# 停止应用
@router.post("/device/app/stop")
def stop_app(request: PackageRequest):
    if not request.packageName:
        return {"code": 400, "message": "Package name is required", "data": None}
    
    result = execute_adb_command(f"adb -s {request.deviceId} shell am force-stop {request.packageName}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Stop failed"), "data": None}


# 提取APK
@router.post("/device/app/extract")
def extract_apk(request: ExtractRequest):
    if not request.packageName or not request.localPath:
        return {"code": 400, "message": "Package name and local path are required", "data": None}
    
    # 获取APK路径
    path_result = execute_adb_command(f"adb -s {request.deviceId} shell pm path {request.packageName}")
    if not path_result["success"]:
        return {"code": 500, "message": path_result.get("error", "Failed to get APK path"), "data": None}
    
    apk_path = path_result["stdout"].strip().replace('package:', '')
    if not apk_path:
        return {"code": 500, "message": "Failed to get APK path", "data": None}
    
    # 确保本地路径存在
    local_dir = os.path.dirname(request.localPath)
    if local_dir and not os.path.exists(local_dir):
        try:
            os.makedirs(local_dir, exist_ok=True)
        except Exception as e:
            return {"code": 500, "message": f"Failed to create directory: {str(e)}", "data": None}
    
    # 提取APK
    result = execute_adb_command(f'adb -s {request.deviceId} pull "{apk_path}" "{request.localPath}"')
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Extract failed"), "data": None}


# 获取应用详细信息
@router.post("/device/app/details")
def get_app_details(request: AppInfoRequest):
    result = execute_adb_command(f"adb -s {request.deviceId} shell dumpsys package {request.packageName}")
    if result["success"]:
        info = {}
        lines = result["stdout"].split('\n')
        
        for line in lines:
            if 'versionName=' in line:
                info["versionName"] = line.split('versionName=')[1].strip()
            elif 'versionCode=' in line:
                info["versionCode"] = line.split('versionCode=')[1].strip()
            elif 'applicationInfo=' in line:
                info["applicationInfo"] = line.split('applicationInfo=')[1].strip()
        
        return {"code": 200, "message": "success", "data": info}
    else:
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}


# 浏览文件系统
@router.post("/device/files/browse")
def browse_files(request: PathRequest):
    # 构建实际的路径，默认在/sdcard目录下
    actual_path = '/sdcard' if request.path == '/' else request.path
    
    # 添加末尾斜杠确保获取目录内容
    command_path = actual_path if actual_path.endswith('/') else actual_path + '/'
    
    result = execute_adb_command(f"adb -s {request.deviceId} shell ls -la {_shell_quote(command_path)}")
    if result and result.get("success"):
        files = []
        stdout = result.get("stdout", "") or ""
        lines = stdout.split('\n')
        
        # 处理每一行输出
        for i, line in enumerate(lines):
            line = line.strip()
            
            if line:
                # 跳过第一行（总文件数信息）
                if i == 0 and 'total' in line:
                    continue
                
                # 解析 ls -la 输出格式
                parts = line.split()
                
                if len(parts) >= 8:
                    permissions = parts[0]
                    is_directory = permissions.startswith('d')
                    size = '-' if is_directory else parts[4]
                    # 文件名可能从第7个部分开始（因为日期时间可能包含空格）
                    name = ' '.join(parts[7:])

                    # 跳过 . 和 .. 两个目录自引用项：前端把返回的 path 直接作为下次浏览路径，
                    # 进入 . 会让路径不断累积成 /xxx/././.
                    if name in ('.', '..'):
                        continue

                    # 修改时间（ls -la: perms links owner group size date time name）
                    mtime = f"{parts[5]} {parts[6]}" if len(parts) >= 9 else ""

                    # 构建完整路径
                    file_path = f"{actual_path}/{name}" if not actual_path.endswith('/') else f"{actual_path}{name}"

                    files.append({
                        "name": name,
                        "path": file_path,
                        "isDirectory": is_directory,
                        "size": size,
                        "permissions": permissions,
                        "mtime": mtime
                    })
        
        return {"code": 200, "message": "success", "data": {"files": files, "currentPath": actual_path}}
    else:
        return {"code": 500, "message": result.get("error", "Unknown error"), "data": None}


# 读取设备上的文本文件
@router.post("/device/files/read")
def read_file(request: FileReadRequest):
    """
    读取设备上的文本文件全文

    经 adb shell cat 读取。设备无此接口能力的旧版前端按 code 404 判定回落，
    本接口正常实现；仅当文件不存在或读取失败时返回 code 500。
    """
    if not request.remotePath:
        return {"code": 400, "message": "remotePath is required", "data": None}

    result = execute_adb_command(f"adb -s {request.deviceId} shell cat {_shell_quote(request.remotePath)}")
    if not result["success"]:
        error_msg = (result.get("error") or "Read file failed").strip()
        return {"code": 500, "message": error_msg, "data": None}

    # 部分 adb 版本的 pty 会把 \n 转成 \r\n，统一回 \n；内容为空则可能是二进制文件
    content = (result.get("stdout") or "").replace("\r\n", "\n")
    return {
        "code": 200,
        "message": "success",
        "data": {"path": request.remotePath, "content": content},
    }


# 图片预览大小上限（字节）：超过不返回，避免拉几十 MB 的图片卡死前端
IMAGE_PREVIEW_MAX_BYTES = 20 * 1024 * 1024


# 读取设备上的图片文件（base64）
@router.post("/device/files/base64")
def read_file_base64(request: FileReadRequest):
    """
    读取设备上的二进制文件（图片预览用），返回 base64 编码。

    经 `adb exec-out base64 <path>` 读取：exec-out 不经 pty，字节流原样透传，
    比 `shell cat` 可靠（shell 模式会把 0x0a/0x0d 做转换，损坏二进制）。
    非 root 读不到（如 /Android/data/<pkg>/ 下应用私有目录）时自动退回 `su 0` 重读。
    返回 data: {base64: str}，不带 data: 前缀，由前端自行拼接 MIME。
    """
    if not request.remotePath:
        return {"code": 400, "message": "remotePath is required", "data": None}

    adb_path = get_adb_path()
    quoted = _shell_quote(request.remotePath)
    # adb 会把参数用空格拼接后交给设备 sh 解析，路径必须自带引号。
    # 先用非 root 读；读不到（如 /Android/data/<pkg>/ 下应用私有目录需 root）再退回 su 0。
    # 注意用 `su 0 cat $p | wc -c` 而非 `su 0 wc -c < $p`：重定向由 shell 自身打开文件，
    # su 只改子进程 uid，重定向仍会以 shell(uid=2000) 身份被拒。
    size = None
    error_msg = "Read file failed"
    for shell_cmd in (f"wc -c < {quoted}", f"su 0 cat {quoted} | wc -c"):
        logger.info(f"Executing ADB command: {request.deviceId} shell {shell_cmd}")
        try:
            stat = subprocess.run([adb_path, "-s", request.deviceId, "shell", shell_cmd],
                                  capture_output=True, timeout=10)
        except subprocess.TimeoutExpired:
            logger.error(f"ADB command timeout: {shell_cmd}")
            return {"code": 500, "message": "Read file timeout", "data": None}
        except Exception as e:
            logger.error(f"ADB command error: {str(e)}")
            return {"code": 500, "message": str(e), "data": None}
        if stat.returncode == 0:
            try:
                size = int((stat.stdout or b"0").decode("ascii", "replace").strip().split()[-1])
                break
            except (ValueError, IndexError):
                error_msg = "无法识别文件大小"
        else:
            error_msg = (stat.stderr or b"Read file failed").decode("utf-8", "replace").strip()
    if size is None:
        return {"code": 500, "message": error_msg, "data": None}
    if size > IMAGE_PREVIEW_MAX_BYTES:
        return {
            "code": 500,
            "message": f"文件过大（{size // 1024 // 1024}MB），超过预览上限，请先导出查看",
            "data": None,
        }

    # adb 会把所有 argv 用空格拼接后交给设备 sh 解析，必须拼成单条带引号的命令。
    # 同样先非 root，失败再 su 0 兜底（应用私有目录）。
    # 注意：exec-out 会把设备端的错误文本（如 `base64: <path>: Permission denied`）
    # 也混进 stdout 且 returncode 仍为 0，因此必须校验输出确为 base64，不能只看返回码。
    _B64_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
    b64 = ""
    error_msg = "Read file failed"
    for exec_cmd in (f"base64 {quoted}", f"su 0 base64 {quoted}"):
        logger.info(f"Executing ADB command: {request.deviceId} exec-out {exec_cmd}")
        try:
            result = subprocess.run(
                [adb_path, "-s", request.deviceId, "exec-out", exec_cmd],
                capture_output=True, timeout=30,
            )
        except subprocess.TimeoutExpired:
            logger.error(f"ADB command timeout: {exec_cmd}")
            return {"code": 500, "message": "Read file timeout", "data": None}
        except Exception as e:
            logger.error(f"ADB command error: {str(e)}")
            return {"code": 500, "message": str(e), "data": None}
        out = result.stdout.decode("ascii", "replace").replace("\r", "").replace("\n", "").strip()
        if result.returncode == 0 and out and _B64_RE.match(out):
            b64 = out
            break
        # 非 base64 输出即设备端报错（可能被混进 stdout），留作错误信息
        err = (result.stderr or b"").decode("utf-8", "replace").strip()
        error_msg = err or out or "Read file failed"

    if not b64:
        return {"code": 500, "message": error_msg, "data": None}

    return {
        "code": 200,
        "message": "success",
        "data": {"path": request.remotePath, "size": size, "base64": b64},
    }


# 删除顶层目录（根、系统分区等）会造成不可逆的严重后果，直接拒绝
PROTECTED_DELETE_PATHS = {
    "/", "/sdcard", "/system", "/data", "/vendor", "/product", "/storage",
    "/odm", "/oem", "/cache", "/persist", "/mnt", "/dev", "/etc", "/bin",
}


def _shell_quote(path: str) -> str:
    """把路径包成单引号并转义内部单引号，防止空格/特殊字符改变 shell 语义"""
    return "'" + path.replace("'", "'\\''") + "'"


# 创建文件夹
@router.post("/device/files/mkdir")
def create_directory(request: PathRequest):
    if not request.path:
        return {"code": 400, "message": "Path is required", "data": None}

    result = execute_adb_command(f"adb -s {request.deviceId} shell mkdir -p {_shell_quote(request.path)}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Mkdir failed"), "data": None}


# 创建空文件
@router.post("/device/files/create")
def create_file(request: PathRequest):
    if not request.path:
        return {"code": 400, "message": "Path is required", "data": None}

    result = execute_adb_command(f"adb -s {request.deviceId} shell touch {_shell_quote(request.path)}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Create file failed"), "data": None}


# 删除文件或文件夹
@router.post("/device/files/delete")
def delete_file(request: PathRequest):
    if not request.path:
        return {"code": 400, "message": "Path is required", "data": None}

    # 规范化后比对（去掉尾部斜杠），防止 "/sdcard/" 绕过顶层保护
    normalized = request.path.rstrip("/") or "/"
    if normalized in PROTECTED_DELETE_PATHS:
        return {"code": 400, "message": f"拒绝删除顶层目录 {normalized}（保护性拦截）", "data": None}

    result = execute_adb_command(f"adb -s {request.deviceId} shell rm -rf {_shell_quote(request.path)}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Delete failed"), "data": None}


# 重命名/移动文件或文件夹
@router.post("/device/files/rename")
def rename_file(request: RenameRequest):
    if not request.path or not request.newPath:
        return {"code": 400, "message": "path and newPath are required", "data": None}

    # 相对新名按源文件所在目录解析，避免 adb shell 把它落到只读的根目录 /
    new_path = request.newPath
    if not new_path.startswith("/"):
        head, _, _ = request.path.rpartition("/")
        new_path = head.rstrip("/") + "/" + new_path

    # 同名视为无操作（含相对名解析后与源文件同名的情况）
    if request.path == new_path:
        return {"code": 200, "message": "success", "data": None}

    # 源路径与目标路径都要做顶层保护（防止把 /system 移走或覆盖）
    for p in (request.path, new_path):
        normalized = p.rstrip("/") or "/"
        if normalized in PROTECTED_DELETE_PATHS:
            return {"code": 400, "message": f"拒绝操作顶层目录 {normalized}（保护性拦截）", "data": None}

    # 目标已存在时 mv 会直接覆盖，先检查拒绝，避免误覆盖
    exists = execute_adb_command(
        f"adb -s {request.deviceId} shell test -e {_shell_quote(new_path)} && echo Y"
    )
    if (exists.get("stdout") or "").strip().endswith("Y"):
        return {"code": 400, "message": "目标路径已存在，请换一个名字", "data": None}

    result = execute_adb_command(
        f"adb -s {request.deviceId} shell mv {_shell_quote(request.path)} {_shell_quote(new_path)}"
    )
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Rename failed"), "data": None}


# 复制文件或文件夹（保留原件，cp -r）
@router.post("/device/files/copy")
def copy_file(request: RenameRequest):
    if not request.path or not request.newPath:
        return {"code": 400, "message": "path and newPath are required", "data": None}

    # 相对新名按源文件所在目录解析，避免 adb shell 把它落到只读的根目录 /
    new_path = request.newPath
    if not new_path.startswith("/"):
        head, _, _ = request.path.rpartition("/")
        new_path = head.rstrip("/") + "/" + new_path

    # 同名视为无操作
    if request.path == new_path:
        return {"code": 200, "message": "success", "data": None}

    # 源路径与目标路径都要做顶层保护
    for p in (request.path, new_path):
        normalized = p.rstrip("/") or "/"
        if normalized in PROTECTED_DELETE_PATHS:
            return {"code": 400, "message": f"拒绝操作顶层目录 {normalized}（保护性拦截）", "data": None}

    # 目标已存在时 cp 会覆盖或复制进内部，先检查拒绝，避免误覆盖
    exists = execute_adb_command(
        f"adb -s {request.deviceId} shell test -e {_shell_quote(new_path)} && echo Y"
    )
    if (exists.get("stdout") or "").strip().endswith("Y"):
        return {"code": 400, "message": "目标路径已存在，请换一个名字", "data": None}

    # 复制目录到其自身子目录会无限递归，直接拒绝
    if new_path.rstrip("/").startswith(request.path.rstrip("/") + "/"):
        return {"code": 400, "message": "目标目录在源目录内部，拒绝复制", "data": None}

    result = execute_adb_command(
        f"adb -s {request.deviceId} shell cp -r {_shell_quote(request.path)} {_shell_quote(new_path)}"
    )
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Copy failed"), "data": None}


# 上传文件
@router.post("/device/files/upload")
async def upload_file(
    deviceId: str = Form(..., description="设备ID"),
    file: UploadFile = File(..., description="要上传的文件"),
    remotePath: str = Form("/sdcard/", description="远程路径，默认为/sdcard/")
):
    import tempfile

    content = await file.read()

    def _push() -> dict:
        # 写临时文件与 adb push 都是阻塞调用，必须在工作线程里跑，
        # 否则会卡住事件循环，导致上传期间其他请求全部排队等待
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name
        try:
            # 构建目标路径
            dest_path = f"{remotePath}/{file.filename}" if not remotePath.endswith('/') else f"{remotePath}{file.filename}"

            return execute_adb_command(f'adb -s {deviceId} push "{tmp_path}" "{dest_path}"', timeout=UPLOAD_TIMEOUT)
        finally:
            # 删除临时文件
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    try:
        result = await asyncio.to_thread(_push)
        if result["success"]:
            return {"code": 200, "message": "success", "data": None}
        else:
            return {"code": 500, "message": result.get("error", "Upload failed"), "data": None}
    except Exception as e:
        logger.error(f"Upload file failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}


# 下载文件
@router.post("/device/files/download")
def download_file(request: FileDownloadRequest):
    if not request.remotePath or not request.localPath:
        return {"code": 400, "message": "Remote path and local path are required", "data": None}
    
    # 确保本地路径存在
    if not os.path.exists(request.localPath):
        try:
            base_name = os.path.basename(request.localPath)
            has_extension = bool(re.search(r'\.[^./\\]+$', base_name))
            
            is_dir = request.localPath.endswith('/') or request.localPath.endswith('\\') or not has_extension
            
            if is_dir:
                os.makedirs(request.localPath, exist_ok=True)
            else:
                local_dir = os.path.dirname(request.localPath)
                if local_dir:
                    os.makedirs(local_dir, exist_ok=True)
        except Exception as e:
            return {"code": 500, "message": f"Failed to create directory: {str(e)}", "data": None}
    
    # 执行 adb pull 命令
    result = execute_adb_command(f'adb -s {request.deviceId} pull "{request.remotePath}" "{request.localPath}"')
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Download failed"), "data": None}


# 按键模拟
@router.post("/device/keyevent")
def key_event(request: KeycodeRequest):
    if not request.keycode:
        return {"code": 400, "message": "Keycode is required", "data": None}
    
    result = execute_adb_command(f"adb -s {request.deviceId} shell input keyevent {request.keycode}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Keyevent failed"), "data": None}


# 基本按键模拟
@router.post("/device/key")
def basic_key(request: BasicKeyRequest):
    # 按键映射
    key_map = {
        'power': 'KEYCODE_POWER',
        'volume_up': 'KEYCODE_VOLUME_UP',
        'volume_down': 'KEYCODE_VOLUME_DOWN',
        'back': 'KEYCODE_BACK',
        'home': 'KEYCODE_HOME',
        'menu': 'KEYCODE_MENU',
        'recent': 'KEYCODE_APP_SWITCH',
        'camera': 'KEYCODE_CAMERA',
        'search': 'KEYCODE_SEARCH'
    }
    
    keycode = key_map.get(request.key)
    if not keycode:
        return {"code": 400, "message": "Invalid key", "data": None}
    
    result = execute_adb_command(f"adb -s {request.deviceId} shell input keyevent {keycode}")
    if result["success"]:
        return {"code": 200, "message": "success", "data": None}
    else:
        return {"code": 500, "message": result.get("error", "Key press failed"), "data": None}


# 启动投屏
@router.post("/device/scrcpy")
def start_scrcpy(request: DeviceIdRequest):
    """
    启动 Scrcpy 投屏
    
    使用内置的 scrcpy 工具，自动获取其完整路径。
    """
    try:
        scrcpy_path = get_scrcpy_path()
        # 使用完整路径启动 scrcpy；--legacy-paste 用 ADB 输入文本而非设备剪贴板 API，
        # 避免 root（uid 0）下 Ctrl+V 触发 getPrimaryClip 的 SecurityException 导致投屏断开
        subprocess.Popen(f'"{scrcpy_path}" -s {request.deviceId} --legacy-paste', shell=True)
        return {"code": 200, "message": "success", "data": None}
    except FileNotFoundError as e:
        return {"code": 500, "message": f"启动投屏失败: {str(e)}", "data": None}
    except Exception as e:
        return {"code": 500, "message": f"启动投屏失败: {str(e)}", "data": None}


# 打开设备运行日志窗口
@router.post("/device/logs")
def open_logs(request: DeviceIdRequest):
    """
    获取当前正在运行的前台应用包名和 PID
    """
    try:
        device_id = request.deviceId
        
        # 1. 获取当前前台应用包名
        result = execute_adb_command(
            f"adb -s {device_id} shell dumpsys window"
        )
        package_name = None
        if result["success"] and result["stdout"]:
            logger.info(f"dumpsys window output length: {len(result['stdout'])}")
            # 在 Python 中过滤包含 mCurrentFocus 或 mFocusedApp 的行
            for line in result["stdout"].split('\n'):
                if 'mCurrentFocus' in line or 'mFocusedApp' in line:
                    logger.info(f"Found focus line: {line.strip()}")
                    # 提取包名部分（格式：u0 com.xxx.xxx/com.xxx.xxx.Activity）
                    match = re.search(r'u0\s+([^/\s]+)', line)
                    if match:
                        package_name = match.group(1).strip()
                        # 清理特殊字符
                        package_name = package_name.replace('{', '').replace('}', '').strip()
                        logger.info(f"Extracted package name: {package_name}")
                        break
        
        # 如果第一种方法失败，尝试备用方法
        if not package_name:
            logger.info("Trying alternative method: dumpsys activity top")
            alt_result = execute_adb_command(
                f"adb -s {device_id} shell dumpsys activity top"
            )
            if alt_result["success"] and alt_result["stdout"]:
                for line in alt_result["stdout"].split('\n'):
                    if 'Run #0' in line or 'ACTIVITY' in line:
                        # 匹配类似：Run #0: ActivityRecord{... u0 com.xxx.xxx/.Activity ...}
                        match = re.search(r'u0\s+([^/\s]+)', line)
                        if match:
                            package_name = match.group(1).strip()
                            package_name = package_name.replace('{', '').replace('}', '').strip()
                            logger.info(f"Alternative method extracted: {package_name}")
                            break
        
        logger.info(f"Current package name: {package_name}")
        
        # 2. 如果获取到包名，获取 PID
        pid = None
        if package_name:
            pid_result = execute_adb_command(
                f"adb -s {device_id} shell pidof {package_name}"
            )
            if pid_result["success"] and pid_result["stdout"].strip():
                # pidof 可能返回多个 PID，取第一个
                pids = pid_result["stdout"].strip().split()
                if pids:
                    pid = int(pids[0])
        logger.info(f"Current PID: {pid}")
        # 3. 打开 CMD 窗口执行 logcat（用完整 adb 路径，安装包内的 adb 不在系统 PATH）
        adb_exe = get_adb_path()
        creationflags = subprocess.CREATE_NEW_CONSOLE if os.name == 'nt' else 0
        if pid:
            logger.info(f"Opening logcat for {device_id}-{package_name} (PID: {pid})")
            subprocess.Popen(
                [adb_exe, '-s', device_id, 'logcat', f'--pid={pid}'],
                creationflags=creationflags,
            )
        else:
            logger.info(f"Opening logcat for {device_id}")
            subprocess.Popen(
                [adb_exe, '-s', device_id, 'logcat'],
                creationflags=creationflags,
            )
        
        return {
            "code": 200,
            "message": "日志窗口已打开",
            "data": {
                "packageName": package_name,
                "pid": pid
            }
        }
    except Exception as e:
        return {"code": 500, "message": f"获取失败: {str(e)}", "data": None}


# ========== 持续抓取日志会话管理 ==========
# 会话表：deviceId -> {"proc": Popen, "path": str, "started": float}
_log_capture_sessions: dict = {}


def _get_foreground_pid(device_id: str) -> Optional[int]:
    """获取当前前台应用的 PID（复用 /device/logs 的前台包名识别逻辑）"""
    package_name = None
    result = execute_adb_command(f"adb -s {device_id} shell dumpsys window")
    if result["success"] and result["stdout"]:
        for line in result["stdout"].split('\n'):
            if 'mCurrentFocus' in line or 'mFocusedApp' in line:
                match = re.search(r'u0\s+([^/\s]+)', line)
                if match:
                    package_name = match.group(1).strip().replace('{', '').replace('}', '').strip()
                    break
    if not package_name:
        alt_result = execute_adb_command(f"adb -s {device_id} shell dumpsys activity top")
        if alt_result["success"] and alt_result["stdout"]:
            for line in alt_result["stdout"].split('\n'):
                if 'Run #0' in line or 'ACTIVITY' in line:
                    match = re.search(r'u0\s+([^/\s]+)', line)
                    if match:
                        package_name = match.group(1).strip().replace('{', '').replace('}', '').strip()
                        break
    if not package_name:
        return None
    pid_result = execute_adb_command(f"adb -s {device_id} shell pidof {package_name}")
    if pid_result["success"] and pid_result["stdout"].strip():
        pids = pid_result["stdout"].strip().split()
        if pids:
            return int(pids[0])
    return None


def _kill_capture_process(session: dict):
    """终止抓取进程（Windows 下 cmd /c 启动的进程树需要 taskkill 整树清理）"""
    proc = session.get("proc")
    if proc is None:
        return
    if proc.poll() is None:
        if os.name == 'nt':
            subprocess.run(
                f'taskkill /PID {proc.pid} /T /F',
                shell=True, capture_output=True, timeout=10,
            )
        else:
            proc.kill()
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


@router.post("/device/logs/capture/start")
def start_log_capture(request: DeviceIdRequest):
    """
    开始持续抓取当前前台应用日志到 D:\log\{SN}\{时间}.log
    """
    try:
        device_id = request.deviceId

        # 已在抓取中则直接返回（幂等）
        if device_id in _log_capture_sessions:
            session = _log_capture_sessions[device_id]
            if session["proc"].poll() is None:
                return {"code": 200, "message": "已在抓取中", "data": {"path": session["path"]}}
            # 进程已死，清理残留会话
            _kill_capture_process(_log_capture_sessions.pop(device_id))

        # 1. 校验设备在线：adb logcat 对不存在的设备会无限挂起，必须先拦截
        devices_result = execute_adb_command("adb devices")
        device_online = False
        if devices_result["success"]:
            for line in devices_result["stdout"].split('\n')[1:]:
                parts = line.strip().split()
                if len(parts) >= 2 and parts[0] == device_id and parts[1] == "device":
                    device_online = True
                    break
        if not device_online:
            return {"code": 400, "message": f"设备 {device_id} 不在线，无法抓取日志", "data": None}

        # 2. 获取前台应用 PID（抓取运行中程序的日志）；获取不到则退化为全量日志
        pid = _get_foreground_pid(device_id)

        # 3. 获取设备 SN 作为目录名（失败回退 deviceId）
        sn = device_id
        sn_result = execute_adb_command(f"adb -s {device_id} shell getprop ro.serialno")
        if sn_result["success"] and sn_result["stdout"].strip():
            sn = sn_result["stdout"].strip()
        sn = re.sub(r'[\\/:*?"<>|]', '_', sn)

        # 4. 生成保存路径：D:\log\{SN}\{yyyyMMdd_HHmmss}.log
        log_root = r"D:\log"
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        save_dir = os.path.join(log_root, sn)
        os.makedirs(save_dir, exist_ok=True)
        save_path = os.path.join(save_dir, f"{timestamp}.log")

        # 5. 启动后台 logcat 进程持续写入文件
        adb_exe = get_adb_path()
        cmd = [adb_exe, '-s', device_id, 'logcat']
        if pid is not None:
            cmd.append(f'--pid={pid}')
        log_file = open(save_path, 'w', encoding='utf-8', errors='replace')
        proc = subprocess.Popen(
            cmd,
            stdout=log_file,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )

        # 6. 短暂等待后确认进程没有立即退出（设备中途掉线等异常）
        time.sleep(1)
        if proc.poll() is not None:
            log_file.close()
            os.remove(save_path) if os.path.exists(save_path) and os.path.getsize(save_path) == 0 else None
            return {"code": 500, "message": "日志抓取进程启动失败，请检查设备连接", "data": None}

        _log_capture_sessions[device_id] = {"proc": proc, "path": save_path, "file": log_file}
        logger.info(f"Log capture started for {device_id} (pid={pid}) -> {save_path}")
        return {
            "code": 200,
            "message": "success",
            "data": {"path": save_path, "pid": pid, "sn": sn},
        }
    except Exception as e:
        return {"code": 500, "message": f"启动日志抓取失败: {str(e)}", "data": None}


@router.post("/device/logs/capture/stop")
def stop_log_capture(request: DeviceIdRequest):
    """
    结束日志抓取，返回日志文件路径和大小
    """
    try:
        device_id = request.deviceId
        session = _log_capture_sessions.pop(device_id, None)
        if session is None:
            return {"code": 400, "message": "该设备没有正在进行的日志抓取", "data": None}

        _kill_capture_process(session)
        log_file = session.get("file")
        if log_file:
            try:
                log_file.close()
            except Exception:
                pass

        save_path = session["path"]
        size = os.path.getsize(save_path) if os.path.exists(save_path) else 0
        logger.info(f"Log capture stopped for {device_id}, file={save_path}, size={size}")
        return {
            "code": 200,
            "message": "success",
            "data": {"path": save_path, "size": size},
        }
    except Exception as e:
        return {"code": 500, "message": f"结束日志抓取失败: {str(e)}", "data": None}


# 打开设备 shell 窗口
@router.post("/device/shell")
def open_shell(request: DeviceIdRequest):
    try:
        # 用完整 adb 路径开新控制台（安装包内的 adb 不在系统 PATH，裸 adb 会报找不到命令）
        adb_exe = get_adb_path()
        subprocess.Popen(
            [adb_exe, '-s', request.deviceId, 'shell'],
            creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == 'nt' else 0,
        )
        return {"code": 200, "message": "success", "data": None}
    except Exception as e:
        return {"code": 500, "message": f"启动 shell 窗口失败: {str(e)}", "data": None}


# 音量流类型映射
def get_stream_type(stream: str) -> str:
    """将音频流类型映射为 Android stream type"""
    stream_map = {
        'media': '3',      # STREAM_MUSIC
        'ring': '2',       # STREAM_RING
        'alarm': '4',      # STREAM_ALARM
        'notification': '5'  # STREAM_NOTIFICATION
    }
    return stream_map.get(stream, '3')


# 获取音量状态
@router.post("/device/volume/status")
async def get_volume_status(request: VolumeStatusRequest):
    """获取设备当前音量状态"""
    try:
        device_id = request.deviceId
        stream_type = get_stream_type(request.stream)
        
        # 获取最大音量
        max_vol_result = execute_adb_command(
            f"adb -s {device_id} shell settings get system volume_{request.stream}_max"
        )
        
        # 如果上面的命令失败，尝试另一种方式
        if not max_vol_result["success"] or not max_vol_result["stdout"].strip():
            max_vol_result = execute_adb_command(
                f"adb -s {device_id} shell dumpsys audio | findstr \"{request.stream}\" | findstr \"max\""
            )
        
        # 获取当前音量
        curr_vol_result = execute_adb_command(
            f"adb -s {device_id} shell settings get system volume_{request.stream}"
        )
        
        # 检查是否静音
        mute_result = execute_adb_command(
            f"adb -s {device_id} shell settings get system mute_streams"
        )
        
        # 解析最大音量
        max_volume = 15  # 默认值
        if max_vol_result["success"] and max_vol_result["stdout"].strip():
            try:
                max_volume = int(max_vol_result["stdout"].strip())
            except:
                pass
        
        # 解析当前音量
        current_volume = 0
        if curr_vol_result["success"] and curr_vol_result["stdout"].strip():
            try:
                current_volume = int(curr_vol_result["stdout"].strip())
            except:
                pass
        
        # 判断是否静音
        is_muted = False
        if mute_result["success"] and mute_result["stdout"].strip():
            try:
                mute_streams = int(mute_result["stdout"].strip())
                stream_bit = 1 << int(stream_type)
                is_muted = bool(mute_streams & stream_bit)
            except:
                pass
        
        return {
            "code": 200,
            "message": "获取成功",
            "data": {
                "currentVolume": current_volume,
                "maxVolume": max_volume,
                "isMuted": is_muted,
                "stream": request.stream
            }
        }
    except Exception as e:
        logger.error(f"获取音量状态失败: {str(e)}")
        return {"code": 500, "message": f"获取音量状态失败: {str(e)}", "data": None}


# 控制音量
@router.post("/device/volume")
async def control_volume(request: VolumeControlRequest):
    """控制设备音量（增加/减小/静音/取消静音）"""
    try:
        device_id = request.deviceId
        action = request.action.lower()
        stream_type = get_stream_type(request.stream)
        
        # 定义按键映射
        key_map = {
            'up': 'KEYCODE_VOLUME_UP',
            'down': 'KEYCODE_VOLUME_DOWN',
            'mute': None,  # 特殊处理
            'unmute': None  # 特殊处理
        }
        
        if action in ['up', 'down']:
            # 音量加减
            keycode = key_map[action]
            result = execute_adb_command(
                f"adb -s {device_id} shell input keyevent {keycode}"
            )
            
            if not result["success"]:
                return {"code": 500, "message": f"音量{action}操作失败", "data": None}
        
        elif action == 'mute':
            # 静音：多种方式尝试
            success = False
            
            # 方法1: 使用 service call 直接调用音频服务（需要root或系统权限）
            result = execute_adb_command(
                f"adb -s {device_id} shell service call audio {7 + int(stream_type)} i32 1"
            )
            if result["success"]:
                success = True
            
            # 方法2: 使用 settings 设置静音标志
            if not success:
                # 先获取当前的 mute_streams 值
                current_mute = execute_adb_command(
                    f"adb -s {device_id} shell settings get system mute_streams"
                )
                
                current_mute_value = 0
                if current_mute["success"] and current_mute["stdout"].strip():
                    try:
                        current_mute_value = int(current_mute["stdout"].strip())
                    except:
                        pass
                
                # 设置对应流的静音位
                new_mute_value = current_mute_value | (1 << int(stream_type))
                result = execute_adb_command(
                    f"adb -s {device_id} shell settings put system mute_streams {new_mute_value}"
                )
                if result["success"]:
                    success = True
            
            # 方法3: 将音量设置为0
            if not success:
                result = execute_adb_command(
                    f"adb -s {device_id} shell settings put system volume_{request.stream} 0"
                )
                if result["success"]:
                    success = True
            
            if not success:
                return {"code": 500, "message": "静音操作失败，请确保设备已授权", "data": None}
        
        elif action == 'unmute':
            # 取消静音：多种方式尝试
            success = False
            
            # 方法1: 使用 service call 直接调用音频服务
            result = execute_adb_command(
                f"adb -s {device_id} shell service call audio {7 + int(stream_type)} i32 0"
            )
            if result["success"]:
                success = True
            
            # 方法2: 清除 settings 中的静音标志
            if not success:
                # 先获取当前的 mute_streams 值
                current_mute = execute_adb_command(
                    f"adb -s {device_id} shell settings get system mute_streams"
                )
                
                current_mute_value = 0
                if current_mute["success"] and current_mute["stdout"].strip():
                    try:
                        current_mute_value = int(current_mute["stdout"].strip())
                    except:
                        pass
                
                # 清除对应流的静音位
                new_mute_value = current_mute_value & ~(1 << int(stream_type))
                result = execute_adb_command(
                    f"adb -s {device_id} shell settings put system mute_streams {new_mute_value}"
                )
                if result["success"]:
                    success = True
            
            # 方法3: 恢复音量到默认值（如果之前被设为0）
            if not success:
                # 获取当前音量，如果为0则设置为一个合理值
                curr_vol = execute_adb_command(
                    f"adb -s {device_id} shell settings get system volume_{request.stream}"
                )
                
                current_volume = 0
                if curr_vol["success"] and curr_vol["stdout"].strip():
                    try:
                        current_volume = int(curr_vol["stdout"].strip())
                    except:
                        pass
                
                if current_volume == 0:
                    # 设置为最大音量的一半
                    result = execute_adb_command(
                        f"adb -s {device_id} shell settings put system volume_{request.stream} 7"
                    )
                    if result["success"]:
                        success = True
            
            if not success:
                return {"code": 500, "message": "取消静音操作失败，请确保设备已授权", "data": None}
        
        else:
            return {"code": 400, "message": f"不支持的操作: {action}，支持的操作: up, down, mute, unmute", "data": None}
        
        # 获取操作后的音量状态
        status_result = await get_volume_status(VolumeStatusRequest(deviceId=device_id, stream=request.stream))
        
        if status_result["code"] == 200:
            return {
                "code": 200,
                "message": "操作成功",
                "data": status_result["data"]
            }
        else:
            return {
                "code": 200,
                "message": "操作成功",
                "data": None
            }
    
    except Exception as e:
        logger.error(f"音量控制失败: {str(e)}")
        return {"code": 500, "message": f"音量控制失败: {str(e)}", "data": None}

# 批量重启设备（异步队列模式，不等待结果）
@router.post("/device/reboot/batch")
async def reboot_devices_batch(request: DeviceIdsRequest):
    """批量发送重启命令，不等待结果"""
    if not request.deviceIds:
        return {"code": 400, "message": "deviceId 列表不能为空", "data": None}

    for did in request.deviceIds:
        task_queue.submit_task(execute_adb_command, f"adb -s {did} reboot")

    return {"code": 200, "message": "重启命令已发送", "data": None}


# 批量执行 Shell 命令（同步返回结果）
@router.post("/device/shell/batch")
async def batch_shell_command(request: DeviceCommandsRequest):
    """批量给设备执行 shell 命令，返回每台设备的 id 和响应"""
    if not request.deviceIds:
        return {"code": 400, "message": "deviceId 列表不能为空", "data": None}
    if not request.command or not request.command.strip():
        return {"code": 400, "message": "command 不能为空", "data": None}

    # 用户输入直接拼进命令字符串会被 execute_adb_command 的全局
    # replace('adb ', '"<内置 adb 路径>" ') 污染，把 Windows 路径注入设备端 shell，
    # 这里改用参数列表调用，命令作为独立参数交给 adb，不做任何字符串替换。
    def exec_on_device(device_id: str) -> dict:
        try:
            proc = subprocess.run(
                [get_adb_path(), "-s", device_id, "shell", request.command],
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=5
            )
            if proc.returncode != 0:
                result = {"success": False, "error": proc.stderr or proc.stdout, "stderr": proc.stderr}
            else:
                result = {"success": True, "stdout": proc.stdout, "stderr": proc.stderr}
        except subprocess.TimeoutExpired:
            result = {"success": False, "error": "Command timeout", "stderr": ""}
        except Exception as e:
            result = {"success": False, "error": str(e), "stderr": ""}
        output = result.get("stdout", "")
        error = result.get("error", "")
        return {
            "deviceId": device_id,
            "success": result["success"],
            "stdout": output.strip() if output else "",
            "stderr": error.strip() if error else "",
        }

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(request.deviceIds)) as executor:
        futures = {executor.submit(exec_on_device, did): did for did in request.deviceIds}
        results = []
        for future in concurrent.futures.as_completed(futures):
            try:
                results.append(future.result())
            except Exception as e:
                did = futures[future]
                logger.error(f"Batch shell failed for {did}: {e}")
                results.append({"deviceId": did, "success": False, "stdout": "", "stderr": str(e)})

    success_count = sum(1 for r in results if r["success"])
    return {
        "code": 200,
        "message": "批量执行完成",
        "data": {
            "total": len(results),
            "successCount": success_count,
            "failedCount": len(results) - success_count,
            "results": results,
        },
    }


# ── 设备性能监控 ──────────────────────────────────────────────────────

def _split_sections(output: str) -> dict:
    """
    按 @@@ 标记把合并输出切成 {标记: 文本} 字典

    一次 adb shell 内用 echo 输出多个分组标记，避免多次往返。
    """
    sections = {}
    current = None
    buffer = []

    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith('@@@'):
            if current:
                sections[current] = '\n'.join(buffer)
            current = stripped
            buffer = []
        elif current:
            buffer.append(line)

    if current:
        sections[current] = '\n'.join(buffer)

    return sections


def _parse_meminfo(output: str) -> dict:
    """解析 /proc/meminfo，返回 {字段名: 数值(kB)} 字典"""
    info = {}
    for line in output.splitlines():
        if ':' not in line:
            continue
        key, _, value = line.partition(':')
        parts = value.split()
        if parts and parts[0].isdigit():
            info[key.strip()] = int(parts[0])
    return info


def _parse_cpu_stat(line: str) -> Optional[dict]:
    """
    解析 /proc/stat 的 cpu 汇总行

    字段顺序：user nice system idle iowait irq softirq steal guest guest_nice
    部分内核无 guest/guest_nice 字段，缺失时补 0。
    """
    parts = line.split()
    if len(parts) < 6 or parts[0] != 'cpu':
        return None

    try:
        values = [int(v) for v in parts[1:11]]
    except ValueError:
        return None

    values += [0] * (10 - len(values))
    keys = ["user", "nice", "system", "idle", "iowait",
            "irq", "softirq", "steal", "guest", "guestNice"]
    return dict(zip(keys, values))


def _cpu_times(stats: dict) -> tuple:
    """
    由 /proc/stat 累计值算出 (busy, total) 两个 jiffies

    guest/guestNice 已计入 user/nice，不能重复累加。
    busy 不含 idle 与 iowait。
    """
    idle_all = stats["idle"] + stats["iowait"]
    total = (stats["user"] + stats["nice"] + stats["system"] + stats["idle"]
             + stats["iowait"] + stats["irq"] + stats["softirq"] + stats["steal"])
    return total - idle_all, total


def _parse_net_dev(output: str) -> dict:
    """
    解析 /proc/net/dev，返回 {网卡名: {"rxBytes": int, "txBytes": int}}

    跳过回环 lo 与虚拟网卡 dummy0。
    """
    interfaces = {}
    for line in output.splitlines():
        if ':' not in line:
            continue

        name, _, rest = line.partition(':')
        name = name.strip()
        if not name or name in ('lo', 'dummy0'):
            continue

        parts = rest.split()
        if len(parts) < 9:
            continue

        try:
            interfaces[name] = {"rxBytes": int(parts[0]), "txBytes": int(parts[8])}
        except ValueError:
            continue

    return interfaces


def _parse_df_data(output: str) -> Optional[dict]:
    """
    从 df -k 输出中取出挂载点为 /data 的分区

    只读分区（/、/vendor、/system_ext 等）常显示 100% 占用，属于正常现象，
    不能作为磁盘使用指标，因此只认 /data。
    """
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 6 or parts[-1] != '/data':
            continue

        try:
            total = int(parts[1])
            used = int(parts[2])
            available = int(parts[3])
        except ValueError:
            continue

        return {
            "mountPoint": "/data",
            "totalBytes": total * 1024,
            "usedBytes": used * 1024,
            "availableBytes": available * 1024,
            "usagePercent": round(used * 100 / total, 2) if total else 0,
        }

    return None


def _parse_cpu_freq(output: str) -> list:
    """
    解析 grep -H 输出的每核频率

    输出形如：/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq:1416000
    注意：cpuinfo_cur_freq（硬件真实频率）需 root，无权限时不可读，
    此处使用 scaling_cur_freq（调频策略当前值），两者语义不同。
    """
    freqs = []
    for line in output.splitlines():
        if ':' not in line:
            continue

        path, _, value = line.rpartition(':')
        value = value.strip()
        if not value.isdigit():
            continue

        match = re.search(r'cpu(\d+)/cpufreq', path)
        core = int(match.group(1)) if match else len(freqs)
        freqs.append({"core": core, "currentKhz": int(value)})

    freqs.sort(key=lambda x: x["core"])
    return freqs


# 获取设备性能快照（内存、CPU 频率、磁盘使用）
@router.post("/device/monitor")
def get_device_monitor(request: MonitorRequest):
    """
    获取设备性能快照：内存占用、CPU 频率、磁盘使用

    单次 adb 往返取回全部指标（实测约 0.2 秒），无采样等待。
    CPU 占用率与网络速率需要两次采样求差值，见 /device/monitor/rate。
    """
    device_id = request.deviceId
    logger.info(f"Getting performance monitor for device: {device_id}")

    command = (
        "echo @@@MEM; head -5 /proc/meminfo; "
        "echo @@@FREQ; grep -H . /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq; "
        "echo @@@MAXFREQ; cat /sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq; "
        "echo @@@DISK; df -k"
    )

    result = execute_adb_command(f'adb -s {device_id} shell "{command}"')
    if not result["success"]:
        error_msg = (result.get("error") or "获取性能数据失败").strip()
        logger.error(f"Monitor failed for {device_id}: {error_msg}")
        return {"code": 500, "message": error_msg, "data": None}

    sections = _split_sections(result["stdout"])

    # 内存
    meminfo = _parse_meminfo(sections.get("@@@MEM", ""))
    mem_total = meminfo.get("MemTotal", 0)
    mem_available = meminfo.get("MemAvailable", 0)
    memory = {
        "totalBytes": mem_total * 1024,
        "usedBytes": (mem_total - mem_available) * 1024,
        "availableBytes": mem_available * 1024,
        "freeBytes": meminfo.get("MemFree", 0) * 1024,
        "cachedBytes": meminfo.get("Cached", 0) * 1024,
        "usagePercent": round((mem_total - mem_available) * 100 / mem_total, 2) if mem_total else 0,
    }

    # CPU 频率
    cores = _parse_cpu_freq(sections.get("@@@FREQ", ""))
    max_freq_raw = sections.get("@@@MAXFREQ", "").strip()
    cpu = {
        "coreCount": len(cores),
        "maxFreqKhz": int(max_freq_raw) if max_freq_raw.isdigit() else None,
        "cores": cores,
    }

    logger.info(f"Monitor done for {device_id}: {len(cores)} core(s)")

    return {
        "code": 200,
        "message": "success",
        "data": {
            "cpu": cpu,
            "memory": memory,
            "disk": _parse_df_data(sections.get("@@@DISK", "")),
        },
    }


# 清理设备内存（释放页缓存 + 杀后台进程）
@router.post("/device/memory/clean")
def clean_device_memory(request: DeviceIdRequest):
    """
    清理设备内存：
    1. 杀掉后台应用进程（am kill-all，只杀缓存态进程，不影响前台应用）
    2. 释放页缓存（sync + /proc/sys/vm/drop_caches=3，需要 root，失败不阻塞）
    返回清理前后的内存占用对比。
    """
    device_id = request.deviceId
    logger.info(f"Cleaning memory for device: {device_id}")

    def _read_memory():
        result = execute_adb_command(f'adb -s {device_id} shell "head -5 /proc/meminfo"')
        if not result["success"]:
            return None
        info = _parse_meminfo(result["stdout"])
        total = info.get("MemTotal", 0)
        available = info.get("MemAvailable", 0)
        if not total:
            return None
        return {
            "totalBytes": total * 1024,
            "availableBytes": available * 1024,
            "usedBytes": (total - available) * 1024,
            "usagePercent": round((total - available) * 100 / total, 2),
        }

    before = _read_memory()
    if before is None:
        return {"code": 500, "message": "读取设备内存信息失败，请检查设备连接", "data": None}

    # 1. 杀后台缓存态进程（不 root 也可用，前台/可见应用不受影响）
    kill_result = execute_adb_command(f"adb -s {device_id} shell am kill-all", timeout=15)
    if not kill_result["success"]:
        logger.warning(f"am kill-all failed on {device_id}: {kill_result.get('error')}")

    # 2. 释放页缓存：需要 root，无 root 设备会失败，忽略错误继续
    execute_adb_command(f'adb -s {device_id} shell "sync; echo 3 > /proc/sys/vm/drop_caches"', timeout=15)

    time.sleep(1)
    after = _read_memory()
    if after is None:
        return {"code": 500, "message": "读取清理后内存信息失败", "data": None}

    freed = before["usedBytes"] - after["usedBytes"]
    logger.info(f"Memory cleaned for {device_id}: freed {freed} bytes")

    return {
        "code": 200,
        "message": "success",
        "data": {
            "before": before,
            "after": after,
            "freedBytes": freed if freed > 0 else 0,
        },
    }


# 获取设备实时速率（CPU 占用率、网络上下行速率）
@router.post("/device/monitor/rate")
def get_device_monitor_rate(request: MonitorRateRequest):
    """
    获取设备实时速率：CPU 占用率、网络上传/下载速率

    采用两次采样求差值（/proc/stat 与 /proc/net/dev 均为开机累计值，
    单次读取只能得到总量，无法得到占用率与速率）。

    采样在设备端 sleep，一次 adb 往返完成，避免两次往返之间被其他请求
    插队导致采样区间失真。
    """
    device_id = request.deviceId
    duration = request.duration if request.duration is not None else 1

    if not isinstance(duration, int) or duration < 1 or duration > 5:
        return {"code": 400, "message": "duration 必须在 1-5 秒范围内", "data": None}

    logger.info(f"Getting performance rate for device: {device_id}, duration={duration}s")

    command = (
        "echo @@@S1; head -1 /proc/stat; "
        "echo @@@N1; cat /proc/net/dev; "
        f"sleep {duration}; "
        "echo @@@S2; head -1 /proc/stat; "
        "echo @@@N2; cat /proc/net/dev"
    )

    result = execute_adb_command(
        f'adb -s {device_id} shell "{command}"',
        timeout=duration + 5,
    )
    if not result["success"]:
        error_msg = (result.get("error") or "获取速率数据失败").strip()
        logger.error(f"Monitor rate failed for {device_id}: {error_msg}")
        return {"code": 500, "message": error_msg, "data": None}

    sections = _split_sections(result["stdout"])

    # CPU 占用率
    stat1 = _parse_cpu_stat(sections.get("@@@S1", ""))
    stat2 = _parse_cpu_stat(sections.get("@@@S2", ""))
    if not stat1 or not stat2:
        logger.error(f"Failed to parse /proc/stat for {device_id}")
        return {"code": 500, "message": "读取 CPU 统计数据失败", "data": None}

    busy1, total1 = _cpu_times(stat1)
    busy2, total2 = _cpu_times(stat2)
    total_delta = total2 - total1
    cpu_usage = round((busy2 - busy1) * 100 / total_delta, 2) if total_delta > 0 else 0

    # 网络速率（计数器在网卡重启后会归零，用 max(...,0) 兜底避免出现负速率）
    net1 = _parse_net_dev(sections.get("@@@N1", ""))
    net2 = _parse_net_dev(sections.get("@@@N2", ""))

    interfaces = []
    for name, current in net2.items():
        previous = net1.get(name)
        if not previous:
            continue

        # 开机至今收发均为 0 的网卡（虚拟隧道口、未启用的 eth0 等）不参与上报
        if current["rxBytes"] == 0 and current["txBytes"] == 0:
            continue

        rx_delta = max(current["rxBytes"] - previous["rxBytes"], 0)
        tx_delta = max(current["txBytes"] - previous["txBytes"], 0)
        interfaces.append({
            "name": name,
            "rxBytes": current["rxBytes"],
            "txBytes": current["txBytes"],
            "rxBytesPerSec": round(rx_delta / duration, 2),
            "txBytesPerSec": round(tx_delta / duration, 2),
        })

    interfaces.sort(key=lambda x: x["name"])

    logger.info(f"Monitor rate done for {device_id}: cpu={cpu_usage}%, {len(interfaces)} interface(s)")

    return {
        "code": 200,
        "message": "success",
        "data": {
            "duration": duration,
            "cpu": {"usagePercent": cpu_usage},
            "network": interfaces,
        },
    }


# 获取设备 CPU 占用 Top 进程（基于 toybox top 两轮采样）
@router.post("/device/monitor/top")
def get_device_monitor_top(request: MonitorRateRequest):
    """
    获取设备 CPU 占用最高的进程列表（top 命令实时快照）

    执行 `top -bn 2 -d 1 -m 10 -s 9`，只解析第二轮输出：
    - `-s 9` 按 %CPU 列排序（toybox top 的 -s 参数是列序号；老格式表头
      显示为 "S[%CPU]"，按列名匹配不到，必须用数字）
    - 单次快照（-bn 1）采样窗口只有约 0.1-0.3 秒且每次不同，数值跳动失真；
      第二轮是完整的 1 秒窗口均值，与交互式 top 同口径
    返回按 %CPU 降序的前 10 个进程。
    """
    device_id = request.deviceId
    logger.info(f"Getting CPU top processes for device: {device_id}")

    result = execute_adb_command(
        f'adb -s {device_id} shell "top -bn 2 -d 1 -m 10 -s 9"',
        timeout=15,
    )
    if not result["success"]:
        error_msg = (result.get("error") or "获取 Top 进程失败").strip()
        logger.error(f"Monitor top failed for {device_id}: {error_msg}")
        return {"code": 500, "message": error_msg, "data": None}

    lines = result["stdout"].splitlines()

    # -bn 2 输出两屏，只解析第二轮（真实 1 秒窗口）：按最后一个表头行截取
    header_idx = [
        i for i, l in enumerate(lines)
        if l.strip().upper().startswith("PID") and "%CPU" in l.upper()
    ]
    if not header_idx:
        logger.error(f"Monitor top: header not found for {device_id}")
        return {"code": 500, "message": "解析 top 输出失败", "data": None}

    processes = []
    for raw in lines[header_idx[-1] + 1:]:
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 11)
        # 数据行固定 12 列: PID USER PR NI VIRT RES SHR S %CPU %MEM TIME+ ARGS
        # （旧版表头显示为 "S[%CPU]" 合并列，但数据行始终是分开的两个字段）
        if len(parts) < 11:
            continue
        command = parts[11] if len(parts) > 11 else ""
        cmd_argv = command.split()
        # top 快照进程自身会进入列表（ARGS 即 top -bn 2 -d 1 -m 10 -s 9），不是设备业务进程
        if cmd_argv and cmd_argv[0].split("/")[-1] == "top" and "-bn" in cmd_argv:
            continue
        try:
            if not parts[0].isdigit() or len(parts[7]) != 1 or not parts[7].isalpha():
                continue
            processes.append({
                "pid": int(parts[0]),
                "user": parts[1],
                "stat": parts[7],
                "cpuPercent": float(parts[8]),
                "memPercent": float(parts[9]),
                "command": command,
            })
        except (ValueError, IndexError):
            # 解析失败的行直接跳过
            continue

    if not processes:
        logger.error(f"Monitor top: no process parsed for {device_id}")
        return {"code": 500, "message": "解析 top 输出失败", "data": None}

    logger.info(f"Monitor top done for {device_id}: {len(processes)} process(es)")

    return {
        "code": 200,
        "message": "success",
        "data": {"processes": processes},
    }


# ---------------- 导入 CA 证书（用户 CA） ----------------
# 按 docs/adb-install-android-ca.md 第 4/7 节：把 PEM 公钥证书写入
# /data/misc/user/0/cacerts-added/<subject_hash_old>.<序号>，
# 对应「设置 → 信任的凭据 → 用户」，而不是需要私钥的「用户凭据」。
CERT_USER_DIR = "/data/misc/user/0/cacerts-added"
CERT_TMP_REMOTE = "/data/local/tmp/user-ca.crt"
CERT_TRUST_STORE_CHANGED = "android.security.action.TRUST_STORE_CHANGED"


def _read_der_tlv(data: bytes, offset: int):
    """读取 DER 中的一个 TLV，返回 (tag, 内容起点, 内容终点, 该 TLV 终点)"""
    tag = data[offset]
    first_len = data[offset + 1]
    if first_len & 0x80:
        length_bytes = first_len & 0x7F
        length = int.from_bytes(data[offset + 2:offset + 2 + length_bytes], "big")
        header_len = 2 + length_bytes
    else:
        length = first_len
        header_len = 2
    value_start = offset + header_len
    value_end = value_start + length
    return tag, value_start, value_end, value_end


def _parse_cert_der(pem_text: str):
    """从 PEM 文本解析 (整张证书 DER, subject Name 的完整 DER)，解析失败返回 (None, None)"""
    match = re.search(
        r"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----",
        pem_text,
        re.S,
    )
    if not match:
        return None, None
    try:
        der = base64.b64decode("".join(match.group(1).split()))
        _, outer_start, _, _ = _read_der_tlv(der, 0)
        _, tbs_start, tbs_end, _ = _read_der_tlv(der, outer_start)
        offset = tbs_start
        fields = []
        while offset < tbs_end and len(fields) < 8:
            tag, _, _, next_offset = _read_der_tlv(der, offset)
            fields.append((tag, der[offset:next_offset]))
            offset = next_offset
        # TBSCertificate: version(可选, 0xA0) / serialNumber / signature / issuer / validity / subject
        subject_index = 5 if fields[0][0] == 0xA0 else 4
        return der, fields[subject_index][1]
    except (IndexError, ValueError, TypeError):
        return None, None


def _cert_hash_old(pem_text: str):
    """等价于 openssl x509 -subject_hash_old -noout：
    MD5(subject Name DER) 的前 4 字节按小端读成 32 位整数，再格式化为 8 位小写十六进制"""
    _, subject_der = _parse_cert_der(pem_text)
    if subject_der is None:
        return None
    digest = hashlib.md5(subject_der).digest()
    return f"{int.from_bytes(digest[:4], 'little'):08x}"


def _cert_fingerprint(pem_text: str):
    """等价于 openssl x509 -fingerprint -sha256 -noout（去掉冒号）：整张证书 DER 的 SHA256"""
    der, _ = _parse_cert_der(pem_text)
    if der is None:
        return None
    return hashlib.sha256(der).hexdigest()


def _cert_subject_cn(pem_text: str) -> Optional[str]:
    """从 PEM 证书解析 subject CN（OID 2.5.4.3），解析失败返回 None"""
    _, subject_der = _parse_cert_der(pem_text)
    if not subject_der:
        return None
    try:
        # subject = SEQUENCE(30) of SET(31) of AttributeTypeAndValue SEQUENCE(30) { OID(06), value }
        tag, seq_start, seq_end, _ = _read_der_tlv(subject_der, 0)
        if tag != 0x30:
            return None
        offset = seq_start
        while offset < seq_end:
            set_tag, set_start, set_end, set_next = _read_der_tlv(subject_der, offset)
            offset = set_next
            if set_tag != 0x31:
                continue
            inner = set_start
            while inner < set_end:
                atv_tag, atv_start, _, atv_next = _read_der_tlv(subject_der, inner)
                inner = atv_next
                if atv_tag != 0x30:
                    continue
                oid_tag, oid_start, oid_end, val_offset = _read_der_tlv(subject_der, atv_start)
                if oid_tag != 0x06 or subject_der[oid_start:oid_end] != b"\x55\x04\x03":
                    continue
                val_tag, val_start, val_end, _ = _read_der_tlv(subject_der, val_offset)
                raw = subject_der[val_start:val_end]
                # BMPString 为 UTF-16BE，其余常见字符串类型都是 UTF-8/ASCII 兼容
                if val_tag == 0x1E:
                    return raw.decode("utf-16-be", errors="replace")
                return raw.decode("utf-8", errors="replace")
    except (IndexError, ValueError, TypeError):
        return None
    return None


def _cert_and_proxy(device_id: str) -> tuple:
    """
    一次 adb 调用同时读取导入证书名称与代理状态，避免多次 shell 往返拖慢设备信息加载。

    返回 (cert_name, proxy_status, proxy_address)：无证书为「无导入证书」，代理未开启为「未开启」且地址为空。
    """
    script = (
        "echo PROXY=$(settings get global http_proxy); "
        f"for f in {CERT_USER_DIR}/*; do "
        "[ -f $f ] && echo ===CERT=== && cat $f && echo ===END===; "
        "done"
    )
    prefix = _root_prefix(device_id)
    if prefix:
        # 非 root 设备：整段脚本交给 su 执行，否则 for/cat 仍在 shell 用户下读不到证书目录
        command = f"adb -s {device_id} shell \"{prefix}sh -c '{script}'\""
    else:
        command = f'adb -s {device_id} shell "{script}"'
    result = execute_adb_command(command, timeout=15)
    output = result.get("stdout", "") if result["success"] else ""

    proxy_status = "未开启"
    proxy_address = ""
    for line in output.splitlines():
        if line.startswith("PROXY="):
            value = line[len("PROXY="):].strip()
            if value and value not in ("null", ":0"):
                proxy_status = "已开启"
                proxy_address = value
            break

    names = []
    for block in output.split("===CERT===")[1:]:
        pem = block.split("===END===", 1)[0]
        name = _cert_subject_cn(pem)
        if name and name not in names:
            names.append(name)
    cert_name = "、".join(names) if names else "无导入证书"
    return cert_name, proxy_status, proxy_address


def _device_is_root(device_id: str) -> bool:
    """判断设备上 adb 是否已是 root 身份（与 serial.py 一致）"""
    result = execute_adb_command(f"adb -s {device_id} shell id -u", timeout=10)
    return result["success"] and result.get("stdout", "").strip() == "0"


def _root_prefix(device_id: str) -> str:
    """返回提权前缀：root 设备返回空串，否则用 su 0（与 serial.py 一致）"""
    return "" if _device_is_root(device_id) else "su 0 "


@router.post("/device/cert/install")
async def install_ca_cert(
    deviceId: str = Form(..., description="设备序列号"),
    file: UploadFile = File(..., description="PEM 格式 CA 证书（.crt/.cer/.pem）"),
):
    """导入 CA 证书为「信任的凭据 → 用户」，按 docs/adb-install-android-ca.md 第 4/7 节执行"""
    if not re.fullmatch(r"[A-Za-z0-9._:\-]+", deviceId or ""):
        return {"code": 400, "message": "设备序列号不合法", "data": None}

    content = await file.read()
    if not content:
        return {"code": 400, "message": "证书文件为空", "data": None}
    if len(content) > 1024 * 1024:
        return {"code": 400, "message": "证书文件过大，请确认选择的是 CA 公钥证书（PEM）", "data": None}

    pem_text = content.decode("utf-8", errors="replace")
    cert_blocks = pem_text.count("-----BEGIN CERTIFICATE-----")
    if cert_blocks == 0:
        return {"code": 400, "message": "请使用 BEGIN CERTIFICATE 的 PEM 证书，不要用 DER/P12", "data": None}
    if cert_blocks > 1:
        return {"code": 400, "message": "请只选择一张 CA 证书（PEM 中检测到多张证书）", "data": None}

    cert_hash = _cert_hash_old(pem_text)
    fingerprint = _cert_fingerprint(pem_text)
    if not cert_hash or not fingerprint:
        return {"code": 400, "message": "证书解析失败，请确认是有效的 PEM 证书", "data": None}

    def _install() -> dict:
        warnings = []

        # 1. 设备在线；非 root 设备用 su 提权（与 serial.py 的 _root_prefix 一致）
        id_result = execute_adb_command(f"adb -s {deviceId} shell id", timeout=10)
        if not id_result["success"]:
            return {
                "code": 500,
                "message": f"设备不在线或 adb shell 执行失败：{id_result.get('error', '未知错误')}",
                "data": None,
            }
        root_prefix = _root_prefix(deviceId)

        # 2. 同指纹跳过；哈希已被别的证书占用时按 .1/.2 递增，不覆盖
        file_name = None
        for index in range(100):
            candidate = f"{cert_hash}.{index}"
            cat_result = execute_adb_command(
                f"adb -s {deviceId} shell {root_prefix}cat {CERT_USER_DIR}/{candidate}", timeout=10
            )
            if not cat_result["success"] or not cat_result.get("stdout", "").strip():
                file_name = candidate
                break
            if _cert_fingerprint(cat_result.get("stdout", "")) == fingerprint:
                return {
                    "code": 200,
                    "message": "该证书已安装（SHA256 指纹相同），无需重复导入",
                    "data": {
                        "alreadyInstalled": True,
                        "fileName": candidate,
                        "hash": cert_hash,
                        "fingerprint": fingerprint,
                        "warnings": [],
                    },
                }
        if file_name is None:
            return {"code": 500, "message": "同名证书哈希冲突过多，无法确定文件名", "data": None}

        # 3. 按文档第 4 节写入，并修正属主/权限
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name
        try:
            commands = [
                (f'adb -s {deviceId} push "{tmp_path}" "{CERT_TMP_REMOTE}"', UPLOAD_TIMEOUT),
                (f"adb -s {deviceId} shell {root_prefix}mkdir -p {CERT_USER_DIR}", 10),
                (f"adb -s {deviceId} shell {root_prefix}cp {CERT_TMP_REMOTE} {CERT_USER_DIR}/{file_name}", 10),
                (f"adb -s {deviceId} shell {root_prefix}chown system:system {CERT_USER_DIR}", 10),
                (f"adb -s {deviceId} shell {root_prefix}chown system:system {CERT_USER_DIR}/{file_name}", 10),
                (f"adb -s {deviceId} shell {root_prefix}chmod 755 {CERT_USER_DIR}", 10),
                (f"adb -s {deviceId} shell {root_prefix}chmod 644 {CERT_USER_DIR}/{file_name}", 10),
            ]
            for command, timeout in commands:
                result = execute_adb_command(command, timeout=timeout)
                if not result["success"]:
                    return {
                        "code": 500,
                        "message": f"安装失败（{command}）：{result.get('error', '未知错误')}",
                        "data": None,
                    }

            # 部分 ROM 没有 restorecon / 不接收该广播，失败只记 warning，不回滚已写入的证书
            optional_commands = [
                (f"adb -s {deviceId} shell {root_prefix}restorecon -R {CERT_USER_DIR}", "restorecon"),
                (
                    f"adb -s {deviceId} shell {root_prefix}am broadcast -a {CERT_TRUST_STORE_CHANGED}",
                    "TRUST_STORE_CHANGED 广播",
                ),
            ]
            for command, label in optional_commands:
                result = execute_adb_command(command, timeout=10)
                if not result["success"]:
                    warnings.append(f"{label} 未成功：{(result.get('error') or '').strip()}")
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

        # 4. ls -lZ 校验：期望 -rw-r--r-- 1 system system
        ls_result = execute_adb_command(
            f"adb -s {deviceId} shell {root_prefix}ls -lZ {CERT_USER_DIR}", timeout=10
        )
        ls_output = ls_result.get("stdout", "") if ls_result["success"] else ""
        cert_line = next(
            (line for line in ls_output.splitlines() if file_name in line), ""
        )
        if not cert_line:
            return {
                "code": 500,
                "message": f"安装后未找到 {file_name}（ls -lZ 输出：{ls_output.strip() or '空'}）",
                "data": None,
            }
        if "rw-r--r--" not in cert_line or cert_line.count("system") < 2:
            warnings.append(f"属主/权限与预期（system:system 644）不一致：{cert_line.strip()}")

        return {
            "code": 200,
            "message": "证书已导入",
            "data": {
                "alreadyInstalled": False,
                "fileName": file_name,
                "hash": cert_hash,
                "fingerprint": fingerprint,
                "lsOutput": ls_output.strip(),
                "warnings": warnings,
            },
        }

    try:
        return await asyncio.to_thread(_install)
    except Exception as e:
        logger.error(f"Install CA cert failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}


# ---------------- 证书仓库（data/certs） ----------------
# 仓库目录：先在本机保存 PEM 证书，再点选直接导入设备；交互参照 APK 仓库
CERT_REPO_DIR = get_data_path() / "certs"


class CertRepoInstallRequest(BaseModel):
    deviceId: str
    certName: str


def _ensure_cert_repo() -> None:
    CERT_REPO_DIR.mkdir(parents=True, exist_ok=True)


def _safe_cert_name(name: str) -> str:
    """证书文件名安全过滤：只保留中英文数字下划线连字符点号，防止路径穿越"""
    name = re.sub(r'[^\w\u4e00-\u9fff.-]', '_', str(name)).strip('._')
    return name or "unnamed"


async def _install_ca_cert_core(device_id: str, filename: str, content: bytes) -> dict:
    """证书安装核心逻辑（install_ca_cert 与仓库安装共用）：PEM 校验 + 写入 cacerts-added"""
    if not re.fullmatch(r"[A-Za-z0-9._:\-]+", device_id or ""):
        return {"code": 400, "message": "设备序列号不合法", "data": None}

    if not content:
        return {"code": 400, "message": "证书文件为空", "data": None}
    if len(content) > 1024 * 1024:
        return {"code": 400, "message": "证书文件过大，请确认选择的是 CA 公钥证书（PEM）", "data": None}

    pem_text = content.decode("utf-8", errors="replace")
    cert_blocks = pem_text.count("-----BEGIN CERTIFICATE-----")
    if cert_blocks == 0:
        return {"code": 400, "message": "请使用 BEGIN CERTIFICATE 的 PEM 证书，不要用 DER/P12", "data": None}
    if cert_blocks > 1:
        return {"code": 400, "message": "请只选择一张 CA 证书（PEM 中检测到多张证书）", "data": None}

    cert_hash = _cert_hash_old(pem_text)
    fingerprint = _cert_fingerprint(pem_text)
    if not cert_hash or not fingerprint:
        return {"code": 400, "message": "证书解析失败，请确认是有效的 PEM 证书", "data": None}

    def _install() -> dict:
        warnings = []

        # 1. 设备在线；非 root 设备用 su 提权（与 serial.py 的 _root_prefix 一致）
        id_result = execute_adb_command(f"adb -s {device_id} shell id", timeout=10)
        if not id_result["success"]:
            return {
                "code": 500,
                "message": f"设备不在线或 adb shell 执行失败：{id_result.get('error', '未知错误')}",
                "data": None,
            }
        root_prefix = _root_prefix(device_id)

        # 2. 同指纹跳过；哈希已被别的证书占用时按 .1/.2 递增，不覆盖
        file_name = None
        for index in range(100):
            candidate = f"{cert_hash}.{index}"
            cat_result = execute_adb_command(
                f"adb -s {device_id} shell {root_prefix}cat {CERT_USER_DIR}/{candidate}", timeout=10
            )
            if not cat_result["success"] or not cat_result.get("stdout", "").strip():
                file_name = candidate
                break
            if _cert_fingerprint(cat_result.get("stdout", "")) == fingerprint:
                return {
                    "code": 200,
                    "message": "该证书已安装（SHA256 指纹相同），无需重复导入",
                    "data": {
                        "alreadyInstalled": True,
                        "fileName": candidate,
                        "hash": cert_hash,
                        "fingerprint": fingerprint,
                        "warnings": [],
                    },
                }
        if file_name is None:
            return {"code": 500, "message": "同名证书哈希冲突过多，无法确定文件名", "data": None}

        # 3. 按文档第 4 节写入，并修正属主/权限
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name
        try:
            commands = [
                (f'adb -s {device_id} push "{tmp_path}" "{CERT_TMP_REMOTE}"', UPLOAD_TIMEOUT),
                (f"adb -s {device_id} shell {root_prefix}mkdir -p {CERT_USER_DIR}", 10),
                (f"adb -s {device_id} shell {root_prefix}cp {CERT_TMP_REMOTE} {CERT_USER_DIR}/{file_name}", 10),
                (f"adb -s {device_id} shell {root_prefix}chown system:system {CERT_USER_DIR}", 10),
                (f"adb -s {device_id} shell {root_prefix}chown system:system {CERT_USER_DIR}/{file_name}", 10),
                (f"adb -s {device_id} shell {root_prefix}chmod 755 {CERT_USER_DIR}", 10),
                (f"adb -s {device_id} shell {root_prefix}chmod 644 {CERT_USER_DIR}/{file_name}", 10),
            ]
            for command, timeout in commands:
                result = execute_adb_command(command, timeout=timeout)
                if not result["success"]:
                    return {
                        "code": 500,
                        "message": f"安装失败（{command}）：{result.get('error', '未知错误')}",
                        "data": None,
                    }

            # 部分 ROM 没有 restorecon / 不接收该广播，失败只记 warning，不回滚已写入的证书
            optional_commands = [
                (f"adb -s {device_id} shell {root_prefix}restorecon -R {CERT_USER_DIR}", "restorecon"),
                (
                    f"adb -s {device_id} shell {root_prefix}am broadcast -a {CERT_TRUST_STORE_CHANGED}",
                    "TRUST_STORE_CHANGED 广播",
                ),
            ]
            for command, label in optional_commands:
                result = execute_adb_command(command, timeout=10)
                if not result["success"]:
                    warnings.append(f"{label} 未成功：{(result.get('error') or '').strip()}")
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

        # 4. ls -lZ 校验：期望 -rw-r--r-- 1 system system
        ls_result = execute_adb_command(
            f"adb -s {device_id} shell {root_prefix}ls -lZ {CERT_USER_DIR}", timeout=10
        )
        ls_output = ls_result.get("stdout", "") if ls_result["success"] else ""
        cert_line = next(
            (line for line in ls_output.splitlines() if file_name in line), ""
        )
        if not cert_line:
            return {
                "code": 500,
                "message": f"安装后未找到 {file_name}（ls -lZ 输出：{ls_output.strip() or '空'}）",
                "data": None,
            }
        if "rw-r--r--" not in cert_line or cert_line.count("system") < 2:
            warnings.append(f"属主/权限与预期（system:system 644）不一致：{cert_line.strip()}")

        return {
            "code": 200,
            "message": "证书已导入",
            "data": {
                "alreadyInstalled": False,
                "fileName": file_name,
                "hash": cert_hash,
                "fingerprint": fingerprint,
                "lsOutput": ls_output.strip(),
                "warnings": warnings,
                "certName": filename,
            },
        }

    try:
        return await asyncio.to_thread(_install)
    except Exception as e:
        logger.error(f"Install CA cert failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}


@router.post("/device/cert/repo/list")
async def list_cert_repo():
    """列出证书仓库（data/certs）中的 PEM 证书文件"""
    try:
        _ensure_cert_repo()
        items = []
        for path in sorted(CERT_REPO_DIR.iterdir()):
            if not path.is_file() or path.suffix.lower() not in (".crt", ".cer", ".pem"):
                continue
            items.append({"name": path.name, "size": path.stat().st_size})
        return {"code": 200, "message": "success", "data": items}
    except Exception as e:
        logger.error(f"List cert repo failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}


@router.post("/device/cert/repo/upload")
async def upload_cert_repo(cert: UploadFile = File(..., description="PEM 格式 CA 证书（.crt/.cer/.pem）")):
    """上传证书到仓库（data/certs）保存，供后续直接导入"""
    try:
        _ensure_cert_repo()
        content = await cert.read()
        if not content:
            return {"code": 400, "message": "证书文件为空", "data": None}
        if len(content) > 1024 * 1024:
            return {"code": 400, "message": "证书文件过大，请确认选择的是 CA 公钥证书（PEM）", "data": None}
        pem_text = content.decode("utf-8", errors="replace")
        if pem_text.count("-----BEGIN CERTIFICATE-----") == 0:
            return {"code": 400, "message": "请使用 BEGIN CERTIFICATE 的 PEM 证书，不要用 DER/P12", "data": None}
        suffix = os.path.splitext(cert.filename or "")[1].lower()
        if suffix not in (".crt", ".cer", ".pem"):
            suffix = ".crt"
        filename = _safe_cert_name(os.path.splitext(cert.filename or "")[0]) + suffix
        path = CERT_REPO_DIR / filename
        with open(path, "wb") as f:
            f.write(content)
        return {"code": 200, "message": "证书已保存到仓库", "data": {"name": filename, "size": len(content)}}
    except Exception as e:
        logger.error(f"Upload cert to repo failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}


@router.post("/device/cert/install-from-repo")
async def install_cert_from_repo(request: CertRepoInstallRequest):
    """把证书仓库（data/certs）里的证书装到指定设备"""
    if not re.fullmatch(r"[A-Za-z0-9._:\-]+", request.deviceId or ""):
        return {"code": 400, "message": "设备序列号不合法", "data": None}
    cert_name = _safe_cert_name(request.certName)
    path = CERT_REPO_DIR / cert_name
    if not path.is_file() or path.suffix.lower() not in (".crt", ".cer", ".pem"):
        return {"code": 404, "message": "仓库中不存在该证书", "data": None}
    try:
        content = path.read_bytes()
    except Exception as e:
        logger.error(f"Read cert from repo failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}
    return await _install_ca_cert_core(request.deviceId, cert_name, content)


@router.post("/device/cert/repo/delete")
async def delete_cert_repo(request: CertRepoInstallRequest):
    """删除证书仓库中的证书文件"""
    cert_name = _safe_cert_name(request.certName)
    path = CERT_REPO_DIR / cert_name
    if not path.is_file():
        return {"code": 404, "message": "仓库中不存在该证书", "data": None}
    try:
        path.unlink()
        return {"code": 200, "message": "证书已删除", "data": {"name": cert_name}}
    except Exception as e:
        logger.error(f"Delete cert from repo failed: {str(e)}")
        return {"code": 500, "message": str(e), "data": None}


_HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")
_DEVICE_ID_RE = re.compile(r"[A-Za-z0-9._:\-]+")


def _proxy_apply(device_id: str, value: str) -> dict:
    """设置或清除全局 HTTP 代理，并回读校验，返回统一信封。"""
    # 1. 设备序列号合法性（防 shell 注入）
    if not _DEVICE_ID_RE.fullmatch(device_id or ""):
        return {"code": 400, "message": "设备序列号不合法", "data": None}

    # 2. 写代理
    result = execute_adb_command(
        f"adb -s {device_id} shell settings put global http_proxy {value}", timeout=10
    )
    if not result["success"]:
        logger.error(f"Set global http_proxy failed: {result.get('error', '')}")
        return {
            "code": 500,
            "message": f"设置代理失败：{result.get('error', '未知错误')}",
            "data": None,
        }

    # 3. 回读校验，确保写入生效
    verify = execute_adb_command(
        f"adb -s {device_id} shell settings get global http_proxy", timeout=10
    )
    current = verify.get("stdout", "").strip() if verify["success"] else ""
    return {
        "code": 200,
        "message": "success",
        "data": {"proxy": current, "deviceId": device_id},
    }


@router.post("/device/proxy/set")
def set_device_proxy(request: ProxySetRequest):
    """设置全局 HTTP 代理（settings put global http_proxy host:port），即时生效。"""
    host = (request.host or "").strip()
    if not _HOST_RE.fullmatch(host):
        return {"code": 400, "message": "代理地址不合法（仅支持 IP 或主机名）", "data": None}
    if not isinstance(request.port, int) or not (1 <= request.port <= 65535):
        return {"code": 400, "message": "代理端口必须在 1-65535 之间", "data": None}
    return _proxy_apply(request.deviceId, f"{host}:{request.port}")


@router.post("/device/proxy/clear")
def clear_device_proxy(request: DeviceIdRequest):
    """清除全局 HTTP 代理（settings put global http_proxy :0）。"""
    return _proxy_apply(request.deviceId, ":0")