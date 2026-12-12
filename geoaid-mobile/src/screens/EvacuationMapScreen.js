import { useEffect, useMemo, useRef, useState } from "react";
import {
  View,
  Text,
  TouchableOpacity,
  StyleSheet,
  ActivityIndicator,
} from "react-native";
import { SafeAreaView } from "react-native-safe-area-context";
import { WebView } from "react-native-webview";
import * as Location from "expo-location";
import AsyncStorage from "@react-native-async-storage/async-storage";
import MobileShell from "../components/MobileShell";
import { PinIcon, NavIconArrow } from "../components/icons";
import { UI } from "../residentPolish";
import { API_BASE } from "../api";

// Evacuation centers and risk areas on a map, for residents.
//
// Uses Leaflet + OpenStreetMap tiles inside a WebView.
//
// Data comes from the DRRM map endpoint:
// GET /api/drrm/map/
//
// Expected response:
// {
//   centers: [...],
//   risk_areas: [
//     {
//       barangay,
//       latitude,
//       longitude,
//       risk_level,
//       description
//     }
//   ]
// }

const DEFAULT_CENTER = { latitude: 8.2286, longitude: 124.2381 };

const escapeJs = (value) => JSON.stringify(String(value ?? ""));

function buildMapHtml() {
  return `<!DOCTYPE html>
<html>
<head>
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no" />
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <style>
    html, body, #map { height: 100%; margin: 0; padding: 0; }
    .evac-pin { display:block; filter: drop-shadow(0 2px 2px rgba(0,0,0,.35)); }
    .user-dot { width:17px; height:17px; border-radius:50%; background:#2563eb; border:3px solid #fff; box-shadow:0 1px 4px rgba(0,0,0,.4); flex:0 0 17px; }
    .user-location-label { display:flex; align-items:center; gap:7px; width:max-content;
      padding:6px 10px; border:1.5px solid #bfdbfe; background:#fff; color:#1d4ed8;
      border-radius:22px; box-shadow:0 3px 10px rgba(15,23,42,.17);
      font:700 12px system-ui,-apple-system,sans-serif; white-space:nowrap; }
  </style>
</head>
<body>
  <div id="map"></div>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <script>
    const map = L.map("map", { zoomControl: false }).setView([${DEFAULT_CENTER.latitude}, ${DEFAULT_CENTER.longitude}], 12);

    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors",
    }).addTo(map);

    L.control.zoom({ position: "bottomright" }).addTo(map);

    const pinSvg = (color) =>
      '<svg xmlns="http://www.w3.org/2000/svg" width="30" height="40" viewBox="0 0 24 32" class="evac-pin">' +
      '<path d="M12 0C5.4 0 0 5.4 0 12c0 9 12 20 12 20s12-11 12-20C24 5.4 18.6 0 12 0z" fill="' + color + '" stroke="#fff" stroke-width="1.5"/>' +
      '<circle cx="12" cy="12" r="4.5" fill="#fff"/></svg>';

    const centerIcon = (status) => L.divIcon({
      className: "",
      html: pinSvg(status === "open" ? "#16a34a" : "#dc2626"),
      iconSize: [30, 40],
      iconAnchor: [15, 40],
    });

    const userIcon = L.divIcon({
      className: "",
      html:
        '<div class="user-location-label"><span class="user-dot"></span>My Current Location</div>',
      iconSize: [167, 34],
      iconAnchor: [12, 17],
    });

    // Risk-area colors match the DRRM web map.
    const RISK = {
      safe: { label: "Safe", color: "#16a34a" },
      low: { label: "Low", color: "#94a3b8" },
      medium: { label: "Medium", color: "#d97706" },
      high: { label: "High", color: "#ea580c" },
      critical: { label: "Critical", color: "#dc2626" },
    };

    const RISK_ORDER = ["safe", "low", "medium", "high", "critical"];
    const RISK_RADIUS_M = 700;

    let markers = [];
    let riskCircles = [];
    let userMarker = null;
    let routeLine = null;
    let routeStartMarker = null;
    let routeRequestSequence = 0;

    function setCenters(centers) {
      markers.forEach((m) => map.removeLayer(m));

      markers = (Array.isArray(centers) ? centers : []).map((c) => {
        const marker = L.marker(
          [c.latitude, c.longitude],
          { icon: centerIcon(c.status) }
        ).addTo(map);

        marker.on("click", () => {
          window.ReactNativeWebView.postMessage(
            JSON.stringify({ type: "select", id: c.id })
          );
        });

        return marker;
      });

      if (centers.length) {
        map.fitBounds(
          L.latLngBounds(centers.map((c) => [c.latitude, c.longitude])),
          { padding: [50, 50], maxZoom: 15 }
        );
      }
    }

    // Draw one 700-meter risk circle per barangay.
    function setRiskAreas(areas) {
      riskCircles.forEach((circle) => map.removeLayer(circle));
      riskCircles = [];

      const grouped = new Map();

      (Array.isArray(areas) ? areas : []).forEach((area) => {
        if (
          area.latitude == null ||
          area.longitude == null ||
          !Number.isFinite(Number(area.latitude)) ||
          !Number.isFinite(Number(area.longitude))
        ) {
          return;
        }

        const barangay = area.barangay || "Unknown barangay";

        if (!grouped.has(barangay)) {
          grouped.set(barangay, {
            latitude: Number(area.latitude),
            longitude: Number(area.longitude),
            items: [],
          });
        }

        grouped.get(barangay).items.push(area);
      });

      grouped.forEach((entry, barangay) => {
        const highestRisk = entry.items.reduce((best, area) => {
          const level = RISK_ORDER.indexOf(
            String(area.risk_level || "").toLowerCase()
          );

          const bestLevel = RISK_ORDER.indexOf(best);

          return level > bestLevel
            ? String(area.risk_level).toLowerCase()
            : best;
        }, "safe");

        const risk = RISK[highestRisk] || RISK.low;

        const descriptions = entry.items.map((area) => {
          const level = String(area.risk_level || "low").toLowerCase();
          const itemRisk = RISK[level] || RISK.low;

          return itemRisk.label + (
            area.description
              ? " — " + String(area.description)
              : ""
          );
        });

        const circle = L.circle(
          [entry.latitude, entry.longitude],
          {
            radius: RISK_RADIUS_M,
            color: risk.color,
            weight: 2,
            dashArray: "6 6",
            fillColor: risk.color,
            fillOpacity: 0.22,
          }
        ).addTo(map);

        circle.bindPopup(
          "<strong>" + barangay + "</strong><br>" +
          "Risk Level: " + risk.label + "<br><br>" +
          descriptions.join("<br>")
        );

        riskCircles.push(circle);
      });
    }

    function focusOn(lat, lng) {
      map.setView([lat, lng], 16, { animate: true });
    }

    function setUserLocation(lat, lng) {
      if (userMarker) {
        userMarker.setLatLng([lat, lng]);
      } else {
        userMarker = L.marker(
          [lat, lng],
          { icon: userIcon, zIndexOffset: 1000 }
        ).addTo(map);
      }
    }

    function clearUserLocation() {
      if (userMarker) {
        map.removeLayer(userMarker);
        userMarker = null;
      }
    }

    function keepInView(lat, lng) {
      if (!map.getBounds().pad(-0.2).contains([lat, lng])) {
        map.panTo([lat, lng], { animate: true });
      }
    }

    // Street-routing services.
    const STREET_ROUTERS = {
      road: {
        url: "https://router.project-osrm.org/route/v1/driving/",
        profile: "driving",
      },
      walk: {
        url: "https://routing.openstreetmap.de/routed-foot/route/v1/foot/",
        profile: "walking",
      },
    };

    async function fetchStreetRoute(endpoints, mode) {
      const router = STREET_ROUTERS[mode];

      if (!router) throw new Error("Unsupported routing mode");

      const coordinates = endpoints
        .map((p) => p[1] + "," + p[0])
        .join(";");

      const url =
        router.url +
        coordinates +
        "?overview=full&geometries=geojson&steps=false";

      const res = await fetch(url);

      if (!res.ok) {
        throw new Error(
          router.profile + " road server returned " + res.status
        );
      }

      const json = await res.json();
      const route = json.routes && json.routes[0];

      if (
        json.code !== "Ok" ||
        !route ||
        !route.geometry ||
        !Array.isArray(route.geometry.coordinates) ||
        route.geometry.coordinates.length < 2
      ) {
        throw new Error(
          "No " + router.profile + " route on mapped streets"
        );
      }

      const snaps = (json.waypoints || []).map(
        (w) => Number(w.distance) || 0
      );

      return {
        snapsM: snaps,
        coords: route.geometry.coordinates.map((c) => [c[1], c[0]]),
        distanceKm: Math.round(route.distance / 10) / 100,
        durationMin: Math.max(1, Math.round(route.duration / 60)),
        profile: router.profile,
      };
    }

    async function setRoute(coords, mode) {
      clearRoute();

      const requestId = routeRequestSequence;

      const allPoints = (Array.isArray(coords) ? coords : []).filter(
        (p) =>
          Array.isArray(p) &&
          p.length === 2 &&
          Number.isFinite(Number(p[0])) &&
          Number.isFinite(Number(p[1]))
      );

      if (allPoints.length < 2) return;

      routeStartMarker = L.circleMarker(allPoints[0], {
        radius: 7,
        color: "#fff",
        weight: 2,
        fillColor: "#2563eb",
        fillOpacity: 1,
      }).addTo(map);

      if (mode === "risk") {
        const MAX_SNAP_M = 300;

        try {
          let street = null;
          let viaUsed = false;

          if (allPoints.length > 2) {
            try {
              const viaTry = await fetchStreetRoute(allPoints, "road");
              const inner = viaTry.snapsM.slice(1, -1);

              if (inner.every((d) => d <= MAX_SNAP_M)) {
                street = viaTry;
                viaUsed = true;
              }
            } catch (e) {
              // Fall back to start-to-destination routing.
            }
          }

          if (!street) {
            street = await fetchStreetRoute(
              [allPoints[0], allPoints[allPoints.length - 1]],
              "road"
            );
          }

          if (requestId !== routeRequestSequence) return;

          routeLine = L.polyline(street.coords, {
            color: "#f97316",
            weight: 5,
            opacity: 0.95,
          }).addTo(map);

          map.fitBounds(routeLine.getBounds(), {
            padding: [38, 38],
            maxZoom: 16,
          });

          window.ReactNativeWebView.postMessage(
            JSON.stringify({
              type: "route_debug",
              ok: true,
              mode: "risk",
              distanceKm: street.distanceKm,
              durationMin: street.durationMin,
              profile: street.profile,
              viaWaypoints: viaUsed,
            })
          );
        } catch (err) {
          if (requestId !== routeRequestSequence) return;

          window.ReactNativeWebView.postMessage(
            JSON.stringify({
              type: "route_debug",
              ok: false,
              mode: "risk",
              error: String(err),
            })
          );
        }

        return;
      }

      const endpoints = [
        allPoints[0],
        allPoints[allPoints.length - 1],
      ];

      try {
        const street = await fetchStreetRoute(endpoints, mode);

        if (requestId !== routeRequestSequence) return;

        routeLine = L.polyline(street.coords, {
          color: mode === "walk" ? "#0d9488" : "#2563eb",
          weight: 5,
          opacity: 0.95,
        }).addTo(map);

        map.fitBounds(routeLine.getBounds(), {
          padding: [38, 38],
          maxZoom: 16,
        });

        window.ReactNativeWebView.postMessage(
          JSON.stringify({
            type: "route_debug",
            ok: true,
            mode,
            distanceKm: street.distanceKm,
            durationMin: street.durationMin,
            profile: street.profile,
          })
        );
      } catch (err) {
        if (requestId !== routeRequestSequence) return;

        window.ReactNativeWebView.postMessage(
          JSON.stringify({
            type: "route_debug",
            ok: false,
            mode,
            error: String(err),
          })
        );
      }
    }

    function clearRoute() {
      routeRequestSequence++;

      if (routeLine) {
        map.removeLayer(routeLine);
        routeLine = null;
      }

      if (routeStartMarker) {
        map.removeLayer(routeStartMarker);
        routeStartMarker = null;
      }
    }

    // Bridge from React Native.
    window.__evacMap = {
      setCenters,
      setRiskAreas,
      focusOn,
      setUserLocation,
      clearUserLocation,
      keepInView,
      setRoute,
      clearRoute,
    };

    window.ReactNativeWebView.postMessage(
      JSON.stringify({ type: "ready" })
    );
  </script>
</body>
</html>`;
}

const MAP_HTML = buildMapHtml();

function EvacuationMapScreen({ navigation, route }) {
  const webviewRef = useRef(null);

  const [mapReady, setMapReady] = useState(false);
  const [centers, setCenters] = useState([]);
  const [riskAreas, setRiskAreas] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  const [locating, setLocating] = useState(false);
  const [tracking, setTracking] = useState(false);
  const [locError, setLocError] = useState("");
  const [routing, setRouting] = useState(false);
  const [routeInfo, setRouteInfo] = useState(null);
  const [routeError, setRouteError] = useState("");
  const [routeRoadStatus, setRouteRoadStatus] = useState("idle");
  const [routeMode, setRouteMode] = useState("road");
  const [roadSummary, setRoadSummary] = useState(null);

  const routePointsRef = useRef(null);
  const watchSubRef = useRef(null);
  const trackTokenRef = useRef(0);
  const lastFixRef = useRef(null);

  const [locationAvailable, setLocationAvailable] = useState(false);

  const focusCenterId = route?.params?.focusCenterId;

  const selected = useMemo(
    () => centers.find((c) => String(c.id) === String(selectedId)) || null,
    [centers, selectedId],
  );

  const runInMap = (js) => webviewRef.current?.injectJavaScript(`${js} true;`);

  // ---- load evacuation centers and risk areas -----------------------------
  useEffect(() => {
    let cancelled = false;

    (async () => {
      try {
        const response = await fetch(`${API_BASE}/api/drrm/map/`);

        if (!response.ok) {
          throw new Error(`Request failed (${response.status})`);
        }

        const data = await response.json();

        if (cancelled) return;

        setCenters(data.centers || []);
        setRiskAreas(data.risk_areas || []);
        setError("");
      } catch (err) {
        console.warn("Failed to load map data:", err.message);

        if (!cancelled) {
          setError(
            "Unable to load evacuation map data. Check your connection and try again.",
          );
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, []);

  // ---- push centers and risk areas into Leaflet ---------------------------
  useEffect(() => {
    if (!mapReady) return;

    runInMap(`window.__evacMap.setCenters(${JSON.stringify(centers)});`);

    runInMap(`window.__evacMap.setRiskAreas(${JSON.stringify(riskAreas)});`);

    if (focusCenterId) {
      const target = centers.find(
        (c) => String(c.id) === String(focusCenterId),
      );

      if (target) {
        setSelectedId(target.id);

        runInMap(
          `window.__evacMap.focusOn(${target.latitude}, ${target.longitude});`,
        );
      }
    }
  }, [mapReady, centers, riskAreas]); // eslint-disable-line react-hooks/exhaustive-deps

  // ---- refresh risk areas when returning to this screen -------------------
  const refreshRiskAreas = async () => {
    try {
      const response = await fetch(`${API_BASE}/api/drrm/map/`);

      if (!response.ok) {
        throw new Error(`Request failed (${response.status})`);
      }

      const data = await response.json();

      setRiskAreas(data.risk_areas || []);
    } catch (err) {
      console.warn("Failed to refresh risk areas:", err.message);
    }
  };

  const handleWebViewMessage = (event) => {
    try {
      const msg = JSON.parse(event.nativeEvent.data);

      if (msg.type === "ready") {
        setMapReady(true);
      }

      if (msg.type === "select") {
        setSelectedId(msg.id);
        setRouteInfo(null);
        setRouteError("");
        setRouteRoadStatus("idle");
        setRoadSummary(null);
        routePointsRef.current = null;

        runInMap("window.__evacMap.clearRoute();");
      }

      if (msg.type === "route_debug") {
        if (msg.ok) {
          setRouteRoadStatus("road_guide");
          setRouteMode(msg.mode);

          setRoadSummary({
            distanceKm: msg.distanceKm,
            durationMin: msg.durationMin,
            profile: msg.profile,
            viaWaypoints: msg.viaWaypoints === true,
          });
        } else {
          setRouteRoadStatus("unavailable");
          setRoadSummary(null);
          console.warn("Street route unavailable:", msg.error);
        }
      }
    } catch (err) {
      console.warn("Bad message from map:", err.message);
    }
  };

  const centerOnMyLocation = () => {
    const fix = lastFixRef.current;

    if (!fix) return;

    runInMap(`window.__evacMap.focusOn(${fix.latitude}, ${fix.longitude});`);
  };

  // ---- live location ------------------------------------------------------
  const applyFix = (coords, recenter) => {
    const { latitude, longitude } = coords;

    lastFixRef.current = { latitude, longitude };
    setLocationAvailable(true);

    runInMap(`window.__evacMap.setUserLocation(${latitude}, ${longitude});`);

    runInMap(
      recenter
        ? `window.__evacMap.focusOn(${latitude}, ${longitude});`
        : `window.__evacMap.keepInView(${latitude}, ${longitude});`,
    );
  };

  const startTracking = async () => {
    setLocError("");

    if (!mapReady) return;
    if (watchSubRef.current) return;

    const token = ++trackTokenRef.current;

    setLocating(true);

    try {
      const { status } = await Location.requestForegroundPermissionsAsync();

      if (status !== "granted") {
        setLocError(
          "Location permission was denied. Enable it in your phone's Settings to show your live location.",
        );
        return;
      }

      if (!(await Location.hasServicesEnabledAsync())) {
        setLocError(
          "Location Services are turned off. Turn them on in your phone's Settings.",
        );
        return;
      }

      if (token !== trackTokenRef.current) return;

      let needsFirstCentre = !focusCenterId;

      const last = await Location.getLastKnownPositionAsync().catch(() => null);

      if (last && token === trackTokenRef.current) {
        applyFix(last.coords, needsFirstCentre);
        needsFirstCentre = false;
      }

      const sub = await Location.watchPositionAsync(
        {
          accuracy: Location.Accuracy.High,
          distanceInterval: 5,
          timeInterval: 2000,
        },
        (pos) => {
          if (token !== trackTokenRef.current) return;

          applyFix(pos.coords, needsFirstCentre);
          needsFirstCentre = false;
        },
      );

      if (token !== trackTokenRef.current) {
        sub.remove();
        return;
      }

      watchSubRef.current = sub;
      setTracking(true);
    } catch (err) {
      console.warn("Could not start location tracking:", err.message);

      setLocError(
        "Could not get your location. Make sure Location Services are turned on.",
      );
    } finally {
      if (token === trackTokenRef.current) {
        setLocating(false);
      }
    }
  };

  const stopTracking = () => {
    trackTokenRef.current += 1;

    watchSubRef.current?.remove();
    watchSubRef.current = null;

    setTracking(false);
    setLocating(false);
  };

  // Start GPS automatically and refresh risk areas when the resident
  // returns to the map screen.
  useEffect(() => {
    if (!mapReady) return undefined;

    const handleFocus = () => {
      refreshRiskAreas();
      startTracking();
    };

    const unsubscribeFocus = navigation.addListener("focus", handleFocus);

    const unsubscribeBlur = navigation.addListener("blur", stopTracking);

    if (navigation.isFocused()) {
      handleFocus();
    }

    return () => {
      unsubscribeFocus();
      unsubscribeBlur();
    };
  }, [mapReady]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    return () => {
      trackTokenRef.current += 1;
      watchSubRef.current?.remove();
      watchSubRef.current = null;
    };
  }, []);

  // ---- evacuation routing -------------------------------------------------
  const getDirections = async (center = null) => {
    if (!mapReady || routing) return;

    setRouting(true);
    setRouteError("");
    setRouteRoadStatus("loading");
    setRoadSummary(null);

    try {
      const mobileNumber =
        (await AsyncStorage.getItem("geoaid_resident_mobile")) || "";

      const params = new URLSearchParams({
        mobile_number: mobileNumber,
      });

      if (center?.id) {
        params.set("center_id", String(center.id));
      }

      const fix = lastFixRef.current;

      if (fix) {
        params.set("lat", String(fix.latitude));
        params.set("lng", String(fix.longitude));
      }

      const response = await fetch(
        `${API_BASE}/api/resident/evacuation/nearest-route/?${params.toString()}`,
      );

      const json = await response.json();
      const result = json.recommended;

      if (
        !response.ok ||
        !result?.eligible ||
        !Array.isArray(result.geometry) ||
        result.geometry.length < 2
      ) {
        setRouteError(
          json.message ||
            "No eligible evacuation route is available right now. Check with Barangay or DRRM staff.",
        );

        runInMap("window.__evacMap.clearRoute();");
        setRouteInfo(null);

        return;
      }

      const src = json.start?.source || "unknown";

      if (src !== "live_gps") {
        setLocError("");
      }

      setSelectedId(result.center.id);

      routePointsRef.current = result.geometry;
      setRouteMode("road");

      runInMap(
        `window.__evacMap.setRoute(${JSON.stringify(result.geometry)}, "road");`,
      );

      setRouteInfo({
        centerName: result.center.name,
        distance_km: result.distance_km,
        est_minutes: result.est_minutes,
        locationSource: src,
        algorithm: json.algorithm || "haversine",
        riskAware: json.avoid_risk === true,
        isRecommended: center == null,
        legs: result.legs || [],
      });
    } catch (err) {
      console.warn("Could not fetch evacuation route:", err.message);

      setRouteError(
        "Could not calculate the route. Check your connection and try again.",
      );

      runInMap("window.__evacMap.clearRoute();");
      setRouteInfo(null);
    } finally {
      setRouting(false);
    }
  };

  const chooseRouteView = (mode) => {
    if (!routePointsRef.current || routeMode === mode) return;

    setRoadSummary(null);
    setRouteRoadStatus("loading");
    setRouteMode(mode);

    runInMap(
      `window.__evacMap.setRoute(${JSON.stringify(routePointsRef.current)}, ${JSON.stringify(mode)});`,
    );
  };

  const closeDetail = () => {
    setSelectedId(null);
    setRouteInfo(null);
    setRouteError("");
    setRouteRoadStatus("idle");
    setRoadSummary(null);
    routePointsRef.current = null;

    runInMap("window.__evacMap.clearRoute();");
  };

  return (
    <MobileShell>
      <SafeAreaView style={styles.screen} edges={["top", "bottom"]}>
        <View style={styles.header}>
          <TouchableOpacity
            onPress={() => navigation.goBack()}
            style={styles.backBtn}
            accessibilityLabel="Back"
          >
            <Text style={styles.backBtnText}>‹</Text>
          </TouchableOpacity>

          <Text style={styles.headerTitle}>Evacuation Map</Text>

          <View style={styles.headerSpacer} />
        </View>

        <View style={styles.routeActionRow}>
          <TouchableOpacity
            style={[
              styles.recommendedBtn,
              (routing || !mapReady) && styles.directionsBtnDisabled,
            ]}
            onPress={() => getDirections()}
            disabled={routing || !mapReady}
            accessibilityRole="button"
            accessibilityLabel="Find GeoAid recommended evacuation route"
          >
            {routing ? (
              <ActivityIndicator color="#fff" size="small" />
            ) : (
              <NavIconArrow color="#fff" />
            )}

            <Text style={styles.recommendedBtnText}>
              Find Recommended Route
            </Text>
          </TouchableOpacity>
        </View>

        <View style={styles.mapInstruction}>
          <Text style={styles.mapInstructionText}>
            GeoAid selects an evacuation center using DRRM records. Road
            directions are separate estimates; always follow official hazard and
            evacuation advisories.
          </Text>
        </View>

        {routeInfo ? (
          <View style={styles.routeBadge}>
            <Text style={styles.routeBadgeTitle} numberOfLines={1}>
              {routeInfo.centerName}
            </Text>

            <View style={styles.routeModeRow}>
              <TouchableOpacity
                onPress={() => chooseRouteView("road")}
                style={[
                  styles.routeModeButton,
                  routeMode === "road" && styles.routeModeActive,
                ]}
                accessibilityRole="button"
                accessibilityLabel="Main roads: driving route from a street map; road hazards are not verified"
              >
                <Text
                  style={[
                    styles.routeModeText,
                    routeMode === "road" && styles.routeModeTextActive,
                  ]}
                >
                  Main roads
                </Text>
              </TouchableOpacity>

              <TouchableOpacity
                onPress={() => chooseRouteView("walk")}
                style={[
                  styles.routeModeButton,
                  routeMode === "walk" && styles.routeModeActive,
                ]}
                accessibilityRole="button"
                accessibilityLabel="Walking: pedestrian street and footpath route"
              >
                <Text
                  style={[
                    styles.routeModeText,
                    routeMode === "walk" && styles.routeModeTextActive,
                  ]}
                >
                  Walking
                </Text>
              </TouchableOpacity>

              <TouchableOpacity
                onPress={() => chooseRouteView("risk")}
                style={[
                  styles.routeModeButton,
                  routeMode === "risk" && styles.routeModeActive,
                ]}
                accessibilityRole="button"
                accessibilityLabel="DRRM: street directions to the DRRM-selected center; not verified for floods or closures"
              >
                <Text
                  style={[
                    styles.routeModeText,
                    routeMode === "risk" && styles.routeModeTextActive,
                  ]}
                >
                  DRRM
                </Text>
              </TouchableOpacity>
            </View>

            <Text style={styles.routeBadgeText}>
              {roadSummary
                ? `${roadSummary.distanceKm} km · about ${roadSummary.durationMin} min · ${roadSummary.profile === "driving" ? "Driving estimate (mapped roads)" : "Walking estimate (mapped paths)"}`
                : routeRoadStatus === "loading"
                  ? "Finding mapped streets…"
                  : "Street route unavailable right now. No route is drawn. Try another option or check your connection."}
            </Text>

            <Text style={styles.routeBadgeNote}>
              {routeMode === "road"
                ? "Blue line: roads mapped for vehicles. Unverified for floods and closures."
                : routeMode === "walk"
                  ? "Teal line: mapped walking paths. Unverified for floods and closures."
                  : `Orange line: mapped road directions to the DRRM-selected center${roadSummary?.viaWaypoints ? ", via DRRM waypoints" : ""}. Unverified for floods and closures; follow official advisories.`}
            </Text>

            <Text style={styles.routeBadgeNote}>
              {routeInfo.algorithm === "dijkstra"
                ? "DRRM graph estimate (not road distance)"
                : "Straight-line (Haversine) distance, not road distance"}
              : {routeInfo.distance_km} km · about {routeInfo.est_minutes} min,
              measured from the{" "}
              {routeInfo.locationSource === "live_gps"
                ? "live GPS position"
                : routeInfo.locationSource === "household_gps"
                  ? "saved household location"
                  : "approximate barangay location"}
              . Used only to pick the center.
            </Text>

            {routeInfo.locationSource !== "live_gps" && (
              <Text style={styles.routeBadgeNote}>
                Starting point:{" "}
                {routeInfo.locationSource === "household_gps"
                  ? "saved household GPS"
                  : "approximate barangay location"}
                . Tap My Current Location for an updated position.
              </Text>
            )}
          </View>
        ) : null}

        <View style={styles.mapWrap}>
          <WebView
            ref={webviewRef}
            originWhitelist={["*"]}
            source={{ html: MAP_HTML }}
            onMessage={handleWebViewMessage}
            style={styles.map}
          />

          <View style={styles.locationToolbar} pointerEvents="box-none">
            <TouchableOpacity
              onPress={locationAvailable ? centerOnMyLocation : startTracking}
              style={styles.locationButton}
              accessibilityRole="button"
              accessibilityLabel={
                locationAvailable
                  ? "My Current Location: recenter the map"
                  : "My Current Location: enable GPS"
              }
              disabled={locating || !mapReady}
            >
              {locating ? (
                <ActivityIndicator size="small" color="#2563eb" />
              ) : (
                <Text style={styles.targetIcon}>◎</Text>
              )}

              <View style={styles.locationTextGroup}>
                <Text style={styles.locationButtonText}>
                  My Current Location
                </Text>

                <Text style={styles.locationStatus}>
                  {locating
                    ? "Finding GPS…"
                    : tracking && !locationAvailable
                      ? "Waiting for GPS signal…"
                      : locationAvailable
                        ? "Live · tap to recenter"
                        : "Tap to enable GPS"}
                </Text>
              </View>
            </TouchableOpacity>
          </View>

          {loading || !mapReady ? (
            <View style={styles.mapOverlay}>
              <ActivityIndicator size="large" color="#2563eb" />

              <Text style={styles.loadingText}>
                Loading evacuation centers…
              </Text>
            </View>
          ) : null}

          {error ? (
            <View style={styles.errorBanner}>
              <Text style={styles.errorBannerText}>{error}</Text>
            </View>
          ) : null}

          {locError ? (
            <TouchableOpacity
              style={styles.errorBanner}
              onPress={() => setLocError("")}
            >
              <Text style={styles.errorBannerText}>
                {locError} (tap to dismiss)
              </Text>
            </TouchableOpacity>
          ) : null}

          {routeError ? (
            <TouchableOpacity
              style={styles.errorBanner}
              onPress={() => setRouteError("")}
            >
              <Text style={styles.errorBannerText}>
                {routeError} (tap to dismiss)
              </Text>
            </TouchableOpacity>
          ) : null}

          {selected && !routeInfo ? (
            <View style={styles.detailCard}>
              <TouchableOpacity
                style={styles.detailClose}
                onPress={closeDetail}
                accessibilityLabel="Close"
              >
                <Text style={styles.detailCloseText}>×</Text>
              </TouchableOpacity>

              <Text style={styles.detailName}>{selected.name}</Text>
              <Text style={styles.detailMeta}>{selected.barangay}</Text>

              <View style={styles.detailRow}>
                <View
                  style={[
                    styles.statusPill,
                    {
                      backgroundColor:
                        selected.status === "open" ? "#dcfce7" : "#fee2e2",
                    },
                  ]}
                >
                  <Text
                    style={[
                      styles.statusPillText,
                      {
                        color:
                          selected.status === "open" ? "#15803d" : "#991b1b",
                      },
                    ]}
                  >
                    {selected.status === "open" ? "OPEN" : "CLOSED"}
                  </Text>
                </View>

                {selected.capacity ? (
                  <Text style={styles.detailMeta}>
                    {selected.occupancy}/{selected.capacity} occupied
                  </Text>
                ) : null}
              </View>

              {!selected.eligible && selected.ineligible_reason ? (
                <Text style={styles.detailWarning}>
                  {selected.ineligible_reason}
                </Text>
              ) : null}

              {selected.approximate ? (
                <Text style={styles.detailNote}>
                  Location is approximate (barangay center).
                </Text>
              ) : null}

              <TouchableOpacity
                style={[
                  styles.directionsBtn,
                  (routing ||
                    selected.status !== "open" ||
                    selected.eligible === false) &&
                    styles.directionsBtnDisabled,
                ]}
                onPress={() => getDirections(selected)}
                disabled={
                  routing ||
                  selected.status !== "open" ||
                  selected.eligible === false
                }
                accessibilityRole="button"
              >
                {routing ? (
                  <ActivityIndicator size="small" color="#fff" />
                ) : (
                  <>
                    <PinIcon color="#fff" />

                    <Text style={styles.directionsBtnText}>
                      {selected.status !== "open" || selected.eligible === false
                        ? "Center Unavailable"
                        : "Route to This Center"}
                    </Text>
                  </>
                )}
              </TouchableOpacity>
            </View>
          ) : !loading && mapReady && centers.length === 0 && !error ? (
            <View style={styles.emptyCard}>
              <Text style={styles.emptyCardText}>
                No evacuation centers have been registered yet.
              </Text>
            </View>
          ) : null}
        </View>
      </SafeAreaView>
    </MobileShell>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1 },

  header: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    paddingHorizontal: 12,
    paddingTop: 12,
    paddingBottom: 8,
  },

  backBtn: {
    width: 42,
    height: 42,
    alignItems: "center",
    justifyContent: "center",
  },

  backBtnText: {
    fontSize: 26,
    color: "#0f172a",
    marginTop: -2,
  },

  headerTitle: {
    flex: 1,
    fontSize: 19,
    fontWeight: "700",
    color: UI.navy,
    textAlign: "center",
  },

  headerSpacer: { width: 42 },

  locationToolbar: {
    position: "absolute",
    top: 12,
    right: 12,
    zIndex: 8,
    elevation: 8,
    alignItems: "flex-end",
    gap: 7,
    maxWidth: "90%",
  },

  locationButton: {
    minHeight: 48,
    flexDirection: "row",
    gap: 10,
    alignItems: "center",
    paddingHorizontal: 13,
    paddingVertical: 8,
    borderRadius: 15,
    borderWidth: 1,
    borderColor: "#dbeafe",
    backgroundColor: "#fff",
    shadowColor: "#000",
    shadowOpacity: 0.12,
    shadowRadius: 6,
    shadowOffset: { width: 0, height: 2 },
    elevation: 5,
  },

  targetIcon: {
    fontSize: 28,
    fontWeight: "700",
    lineHeight: 32,
    color: "#2563eb",
  },

  locationTextGroup: { flexShrink: 1 },

  locationButtonText: {
    fontSize: 14,
    fontWeight: "700",
    color: "#1d4ed8",
  },

  locationStatus: {
    fontSize: 11,
    color: "#64748b",
    marginTop: 1,
  },

  routeActionRow: {
    paddingHorizontal: 12,
    paddingTop: 7,
    paddingBottom: 4,
    backgroundColor: "#fff",
  },

  recommendedBtn: {
    minHeight: 46,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 10,
    paddingHorizontal: 14,
    paddingVertical: 9,
    borderRadius: 11,
    backgroundColor: "#2563eb",
  },

  recommendedBtnText: {
    fontWeight: "700",
    fontSize: 15,
    color: "#fff",
    flexShrink: 1,
    textAlign: "center",
  },

  mapInstruction: {
    backgroundColor: "#fff",
    paddingHorizontal: 12,
    paddingBottom: 7,
  },

  mapInstructionText: {
    textAlign: "center",
    color: UI.muted,
    fontSize: 12,
    lineHeight: 18,
  },

  mapWrap: { flex: 1, minHeight: 180 },

  map: {
    flex: 1,
    backgroundColor: "#eef0f3",
  },

  mapOverlay: {
    ...StyleSheet.absoluteFillObject,
    alignItems: "center",
    justifyContent: "center",
    gap: 10,
    backgroundColor: "#f8fafc",
  },

  loadingText: {
    fontSize: 13,
    color: "#64748b",
  },

  errorBanner: {
    position: "absolute",
    top: 78,
    left: 12,
    right: 12,
    zIndex: 10,
    backgroundColor: "#fff7ed",
    borderWidth: 1,
    borderColor: "#fed7aa",
    borderRadius: 10,
    padding: 10,
  },

  errorBannerText: {
    color: "#9a3412",
    fontSize: 12,
  },

  routeBadge: {
    marginHorizontal: 12,
    marginTop: 6,
    marginBottom: 7,
    backgroundColor: "#fff",
    borderRadius: 12,
    borderWidth: 1,
    borderColor: "#bfdbfe",
    paddingHorizontal: 12,
    paddingVertical: 9,
  },

  routeModeRow: {
    flexDirection: "row",
    gap: 8,
    marginVertical: 6,
  },

  routeModeButton: {
    flex: 1,
    minWidth: 0,
    minHeight: 36,
    justifyContent: "center",
    alignItems: "center",
    borderRadius: 9,
    borderWidth: 1,
    borderColor: "#bfdbfe",
    backgroundColor: "#eff6ff",
    paddingHorizontal: 6,
  },

  routeModeActive: {
    borderColor: "#2563eb",
    backgroundColor: "#2563eb",
  },

  routeModeText: {
    color: "#1d4ed8",
    fontWeight: "700",
    fontSize: 12,
    textAlign: "center",
  },

  routeModeTextActive: { color: "#fff" },

  routeBadgeTitle: {
    color: "#1d4ed8",
    fontSize: 13,
    fontWeight: "800",
    marginBottom: 3,
  },

  routeBadgeText: {
    color: "#0f172a",
    fontSize: 13,
    fontWeight: "700",
    lineHeight: 18,
  },

  routeBadgeNote: {
    color: "#64748b",
    fontSize: 11,
    lineHeight: 16,
    marginTop: 3,
  },

  detailCard: {
    position: "absolute",
    left: 12,
    right: 12,
    bottom: 16,
    backgroundColor: "#fff",
    borderRadius: 16,
    padding: 16,
    shadowColor: "#000",
    shadowOpacity: 0.15,
    shadowRadius: 12,
    shadowOffset: { width: 0, height: 4 },
    elevation: 6,
  },

  detailClose: {
    position: "absolute",
    top: 8,
    right: 8,
    width: 28,
    height: 28,
    alignItems: "center",
    justifyContent: "center",
  },

  detailCloseText: {
    fontSize: 20,
    color: "#94a3b8",
  },

  detailName: {
    fontSize: 16,
    fontWeight: "700",
    color: "#0f172a",
    paddingRight: 24,
  },

  detailMeta: {
    fontSize: 13,
    color: "#526176",
    marginTop: 2,
    flexShrink: 1,
  },

  detailRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 10,
    marginTop: 10,
  },

  statusPill: {
    borderRadius: 12,
    paddingHorizontal: 10,
    paddingVertical: 4,
  },

  statusPillText: {
    fontSize: 12,
    fontWeight: "700",
  },

  detailWarning: {
    fontSize: 13,
    lineHeight: 19,
    color: "#9a3412",
    marginTop: 8,
  },

  detailNote: {
    fontSize: 12,
    color: "#94a3b8",
    marginTop: 6,
    fontStyle: "italic",
  },

  directionsBtn: {
    flexDirection: "row",
    gap: 6,
    backgroundColor: "#2563eb",
    borderRadius: 10,
    paddingVertical: 12,
    alignItems: "center",
    justifyContent: "center",
    marginTop: 14,
  },

  directionsBtnText: {
    color: "#fff",
    fontWeight: "700",
    fontSize: 15,
  },

  directionsBtnDisabled: { opacity: 0.7 },

  emptyCard: {
    position: "absolute",
    left: 16,
    right: 16,
    bottom: 24,
    backgroundColor: "#fff",
    borderRadius: 12,
    padding: 16,
    borderWidth: 1,
    borderColor: "#eef0f3",
  },

  emptyCardText: {
    fontSize: 13,
    color: "#64748b",
    textAlign: "center",
  },
});

export default EvacuationMapScreen;
