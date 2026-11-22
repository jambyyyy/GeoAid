import Constants from "expo-constants";
import { Platform } from "react-native";

const PRODUCTION_API_URL =
  process.env.EXPO_PUBLIC_API_URL || "https://jamby.pythonanywhere.com";

function getApiUrl() {
  const port = 8000;

  if (__DEV__) {
    if (Platform.OS === "web") {
      return `http://${window.location.hostname}:${port}`;
    }

    const hostUri =
      Constants.expoConfig?.hostUri ||
      Constants.expoGoConfig?.debuggerHost ||
      Constants.manifest2?.extra?.expoClient?.hostUri;

    const host = hostUri?.split(":")[0];
    if (host) return `http://${host}:${port}`;
  }

  return PRODUCTION_API_URL;
}

export const API_BASE = getApiUrl();

console.log("API_BASE is:", API_BASE);
