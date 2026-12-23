export async function requestDeviceLocation(): Promise<{
  latitude: number;
  longitude: number;
}> {
  let sysErr = "";
  if (typeof window !== "undefined" && window.paDesktop?.getSystemLocation) {
    try {
      const res = await window.paDesktop.getSystemLocation();
      if (res.ok && typeof res.latitude === "number" && typeof res.longitude === "number") {
        return { latitude: res.latitude, longitude: res.longitude };
      }
      sysErr = res.error || "";
    } catch {
      // Fall through to browser geolocation
    }
  }

  if (typeof navigator !== "undefined" && navigator.geolocation) {
    try {
      const pos = await new Promise<GeolocationPosition>((resolve, reject) => {
        navigator.geolocation.getCurrentPosition(resolve, reject, {
          enableHighAccuracy: false,
          timeout: 8000,
          maximumAge: 300_000,
        });
      });
      return {
        latitude: Number(pos.coords.latitude.toFixed(4)),
        longitude: Number(pos.coords.longitude.toFixed(4)),
      };
    } catch (err) {
      const code =
        err && typeof err === "object" && "code" in err
          ? Number((err as { code?: number }).code)
          : 0;
      if (code === 1) {
        throw new Error("位置权限已被拒绝，请在系统设置中允许位置访问，或直接手动输入城市名。");
      }
    }
  }

  throw new Error(
    sysErr || "未能获取当前位置，请确认已开启系统位置权限，或直接手动输入城市名（如 北京 / 上海）。"
  );
}
