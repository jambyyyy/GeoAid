import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import "./PurokDashboard.css";
import Sidebar from "../../components/sidebar";
import { Paginated } from "../../components/Pagination";
import { API_URL } from "../../config";

// ID photos come back as a path like /media/household_ids/abc.jpg.
const idPhotoSrc = (path) =>
  /^https?:\/\//i.test(path) ? path : `${API_URL}${path}`;

const navItems = ["Dashboard", "Household Registration", "Reports"];

// Remembers the selected page/tab in sessionStorage so a browser refresh
// keeps you where you were instead of jumping back to "Dashboard". The
// saved value is cleared on logout and ignored if it is no longer valid.
function usePersistedChoice(key, fallback, isValid) {
  const [value, setValue] = useState(() => {
    try {
      const saved = sessionStorage.getItem(key);
      if (saved && isValid(saved)) return saved;
    } catch {
      /* storage unavailable — use the default */
    }
    return fallback;
  });

  useEffect(() => {
    try {
      sessionStorage.setItem(key, value);
    } catch {
      /* ignore */
    }
  }, [key, value]);

  return [value, setValue];
}

const sectionInfo = (barangay) => ({
  Dashboard: {
    title: "Purok President Dashboard",
    subtitle: `Overview of household registrations awaiting your review${barangay ? ` — Brgy. ${barangay}` : ""}`,
  },
  "Household Registration": {
    title: "Household Registration Review",
    subtitle: `Verify household submissions${barangay ? ` from Brgy. ${barangay}` : ""}, then approve to forward to Barangay Staff`,
  },
  Reports: {
    title: "Reports",
    subtitle: `Registration activity for ${barangay ? `Brgy. ${barangay}` : "your Purok"}`,
  },
});

const FLAG_CLASS = {
  PWD: "flag-pwd",
  "4Ps": "flag-4ps",
  Pregnant: "flag-pregnant",
  Elderly: "flag-elderly",
  "Child<5": "flag-child5",
};

const STATUS_LABEL = {
  pending: "Pending review",
  approved: "Forwarded to Barangay",
  rejected: "Info issues",
};

function CheckIcon() {
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none">
      <path
        d="M20 6 9 17l-5-5"
        stroke="currentColor"
        strokeWidth="2.25"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function XIcon() {
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none">
      <path
        d="M18 6 6 18M6 6l12 12"
        stroke="currentColor"
        strokeWidth="2.25"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function ChevronIcon({ open }) {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      style={{
        transform: open ? "rotate(180deg)" : "none",
        transition: "0.2s",
      }}
    >
      <path
        d="M6 9l6 6 6-6"
        stroke="currentColor"
        strokeWidth="2.25"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function MapPinIcon() {
  return (
    <svg width="12" height="12" viewBox="0 0 24 24" fill="none">
      <path
        d="M12 21s7-6.5 7-12a7 7 0 1 0-14 0c0 5.5 7 12 7 12Z"
        stroke="currentColor"
        strokeWidth="1.75"
      />
      <circle
        cx="12"
        cy="9"
        r="2.25"
        stroke="currentColor"
        strokeWidth="1.75"
      />
    </svg>
  );
}

function HouseholdCard({ household, expanded, onToggle, onApprove, onReject }) {
  const head =
    household.members.find((m) => m.relation === "Head") ||
    household.members[0];

  // ID photo shown in a pop-up instead of a new browser tab.
  const [idView, setIdView] = useState(null); // { src, name }
  useEffect(() => {
    if (!idView) return undefined;
    const onKey = (e) => {
      if (e.key === "Escape") setIdView(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [idView]);

  return (
    <div className="household-card">
      <div className="household-header">
        <div className="household-avatar">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
            <path
              d="M17 21v-2a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v2"
              stroke="currentColor"
              strokeWidth="1.75"
              strokeLinecap="round"
            />
            <circle
              cx="10"
              cy="7"
              r="4"
              stroke="currentColor"
              strokeWidth="1.75"
            />
            <path
              d="M17.5 3.5a4 4 0 0 1 0 7.5M22 21v-2a4 4 0 0 0-3-3.87"
              stroke="currentColor"
              strokeWidth="1.75"
              strokeLinecap="round"
            />
          </svg>
        </div>

        <div className="household-info">
          <div className="household-title-row">
            <span className="household-name">
              {household.family_name} Family
            </span>
            <span className="household-gaid">{household.id}</span>
            {household.flags.map((flag) => (
              <span
                key={flag}
                className={`flag-badge ${FLAG_CLASS[flag] || ""}`}
              >
                {flag}
              </span>
            ))}
          </div>
          <p className="household-meta">
            Head: {head.name} · {household.members.length} members ·{" "}
            {household.address}
          </p>
          <p className="household-submitted">Submitted {household.submitted}</p>
        </div>

        <div className="household-actions">
          {household.status === "pending" ? (
            <>
              <button
                type="button"
                className="btn-review"
                onClick={() => onToggle(household.id)}
              >
                <ChevronIcon open={expanded} />
                {expanded ? "Collapse" : "Review"}
              </button>
              <button
                type="button"
                className="btn-approve"
                onClick={() => onApprove(household.id)}
              >
                <CheckIcon /> Approve
              </button>
              <button
                type="button"
                className="btn-reject"
                onClick={() => onReject(household.id)}
              >
                <XIcon /> Reject
              </button>
            </>
          ) : (
            <span className={`status-pill status-pill-${household.status}`}>
              {STATUS_LABEL[household.status]}
            </span>
          )}
        </div>
      </div>

      {expanded && (
        <div className="household-body">
          <div>
            <p className="household-body-label">Family members</p>
            <div className="members-list">
              {household.members.map((m) => (
                <div key={m.name} className="member-row">
                  <div className="member-avatar">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none">
                      <circle
                        cx="12"
                        cy="8"
                        r="4"
                        stroke="currentColor"
                        strokeWidth="1.75"
                      />
                      <path
                        d="M4 20c0-3.314 3.582-6 8-6s8 2.686 8 6"
                        stroke="currentColor"
                        strokeWidth="1.75"
                      />
                    </svg>
                  </div>
                  <div>
                    <p className="member-name">{m.name}</p>
                    <p className="member-meta">
                      {m.relation} · Age {m.age}
                      {m.tag && <span className="member-tag"> · {m.tag}</span>}
                    </p>
                  </div>
                  {m.id_photo ? (
                    <button
                      type="button"
                      onClick={() =>
                        setIdView({ src: idPhotoSrc(m.id_photo), name: m.name })
                      }
                      title="View ID"
                      style={{
                        marginLeft: "auto",
                        flexShrink: 0,
                        padding: 0,
                        border: "none",
                        background: "none",
                        cursor: "zoom-in",
                      }}
                    >
                      <img
                        src={idPhotoSrc(m.id_photo)}
                        alt={`ID of ${m.name}`}
                        style={{
                          width: 64,
                          height: 44,
                          objectFit: "cover",
                          borderRadius: 6,
                          border: "1px solid #e2e8f0",
                          display: "block",
                        }}
                      />
                    </button>
                  ) : (
                    <span
                      className="member-meta"
                      style={{ marginLeft: "auto", flexShrink: 0 }}
                    >
                      No ID
                    </span>
                  )}
                </div>
              ))}
            </div>
          </div>

          <div>
            <p className="household-body-label">Household details</p>
            <dl className="details-list">
              <div className="details-row">
                <dt>Address</dt>
                <dd>{household.address}</dd>
              </div>
              <div className="details-row">
                <dt>GPS coordinates</dt>
                <dd>
                  {household.gps_lat != null && household.gps_lng != null
                    ? `${household.gps_lat.toFixed(4)}°N, ${household.gps_lng.toFixed(4)}°E`
                    : "Not pinned"}
                </dd>
              </div>
              <div className="details-row">
                <dt>Purok</dt>
                <dd>{household.purok}</dd>
              </div>
              <div className="details-row">
                <dt>Barangay</dt>
                <dd>{household.barangay}</dd>
              </div>
              <div className="details-row">
                <dt>Total members</dt>
                <dd>{household.members.length} persons</dd>
              </div>
              <div className="details-row">
                <dt>Priority flags</dt>
                <dd>
                  {household.flags.length ? household.flags.join(", ") : "None"}
                </dd>
              </div>
            </dl>

            {household.gps_lat != null && household.gps_lng != null && (
              <div className="mini-map">
                <div className="mini-map-pin" />
                <span className="mini-map-coord">
                  <MapPinIcon /> {household.gps_lat.toFixed(4)}°N,{" "}
                  {household.gps_lng.toFixed(4)}°E
                </span>
              </div>
            )}
          </div>
        </div>
      )}

      {idView && (
        <div
          role="dialog"
          aria-modal="true"
          onClick={() => setIdView(null)}
          style={{
            position: "fixed",
            inset: 0,
            background: "rgba(15, 23, 42, 0.7)",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            zIndex: 100,
            padding: 20,
          }}
        >
          <div
            onClick={(e) => e.stopPropagation()}
            style={{
              background: "#fff",
              borderRadius: 14,
              padding: 16,
              maxWidth: "min(92vw, 760px)",
              maxHeight: "92vh",
              display: "flex",
              flexDirection: "column",
              gap: 12,
              boxShadow: "0 20px 48px rgba(15, 23, 42, 0.35)",
            }}
          >
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 16,
              }}
            >
              <strong style={{ fontSize: 15, color: "#111827" }}>
                Valid ID · {idView.name}
              </strong>
              <button
                type="button"
                onClick={() => setIdView(null)}
                style={{
                  padding: "7px 14px",
                  border: "1px solid #e2e8f0",
                  borderRadius: 10,
                  background: "#fff",
                  color: "#475569",
                  fontSize: 13,
                  fontWeight: 600,
                  cursor: "pointer",
                }}
              >
                Close
              </button>
            </div>
            <img
              src={idView.src}
              alt={`ID of ${idView.name}`}
              style={{
                maxWidth: "100%",
                maxHeight: "75vh",
                objectFit: "contain",
                borderRadius: 8,
              }}
            />
          </div>
        </div>
      )}
    </div>
  );
}

function ConfirmModal({ action, onConfirm, onCancel, isSubmitting }) {
  if (!action) return null;

  const isApprove = action.type === "approve";

  return (
    <div className="modal-overlay" role="dialog" aria-modal="true">
      <div className="modal-box">
        <h3>
          {isApprove ? "Approve this household?" : "Reject this household?"}
        </h3>
        <p>
          {isApprove
            ? `${action.familyName} Family will be marked approved and forwarded to Barangay Staff for final confirmation.`
            : `${action.familyName} Family will be flagged for info issues and sent back for correction.`}
        </p>
        <div className="modal-actions">
          <button
            type="button"
            className="modal-btn-cancel"
            onClick={onCancel}
            disabled={isSubmitting}
          >
            Cancel
          </button>
          <button
            type="button"
            className={`modal-btn-confirm ${isApprove ? "approve" : "reject"}`}
            onClick={onConfirm}
            disabled={isSubmitting}
          >
            {isSubmitting
              ? "Please wait…"
              : isApprove
                ? "Yes, Approve"
                : "Yes, Reject"}
          </button>
        </div>
      </div>
    </div>
  );
}

function PurokDashboard() {
  const navigate = useNavigate();
  const username = sessionStorage.getItem("geoaid_user") || "Purok President";

  // --- Generate Report form: title + content -> downloadable PDF ---
  const [reportForm, setReportForm] = useState({
    title: "",
    content: "",
    disaster_type_id: "",
    date_from: "",
    date_to: "",
  });
  const [isSubmittingReport, setIsSubmittingReport] = useState(false);
  const [reportFormError, setReportFormError] = useState("");
  const handleReportFieldChange = (field, value) => {
    setReportForm((prev) => ({ ...prev, [field]: value }));
  };

  const handleGenerateReport = async (e) => {
    e.preventDefault();
    setReportFormError("");

    if (
      reportForm.date_from &&
      reportForm.date_to &&
      reportForm.date_from > reportForm.date_to
    ) {
      setReportFormError("The start date must be on or before the end date.");
      return;
    }

    setIsSubmittingReport(true);
    try {
      // The server builds the PDF (your title + content on top, then the
      // latest data for your role) and sends it back as a download.
      const response = await fetch(`${API_URL}/api/reports/pdf/`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...reportForm, username }),
      });

      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        setReportFormError(
          data.message || "Could not generate this report. Please try again.",
        );
        return;
      }

      const cd = response.headers.get("Content-Disposition") || "";
      const match = /filename="?([^"]+)"?/.exec(cd);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = match ? match[1] : "GeoAid_Report.pdf";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setReportForm({ title: "", content: "", disaster_type_id: "" });
    } catch (err) {
      console.error(err);
      setReportFormError("Unable to connect to the server.");
    } finally {
      setIsSubmittingReport(false);
    }
  };

  const [activeItem, setActiveItem] = usePersistedChoice(
    "geoaid_purok_page",
    "Dashboard",
    (v) => v in sectionInfo(""),
  );
  const [dashboardData, setDashboardData] = useState(null);
  const [households, setHouseholds] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const [activeTab, setActiveTab] = usePersistedChoice(
    "geoaid_purok_tab",
    "pending",
    (v) => ["pending", "approved", "rejected"].includes(v),
  );
  const [expandedId, setExpandedId] = useState(null);
  const [toast, setToast] = useState(null);
  const [pendingAction, setPendingAction] = useState(null); // { id, type, familyName }
  const [isReviewing, setIsReviewing] = useState(false);

  // The backend resolves this account's barangay from `username` itself
  // (Django admin > Users > First Name), so no extra login-page changes
  // are needed for this to be scoped correctly.
  const barangay = dashboardData?.barangay || "";

  useEffect(() => {
    const fetchDashboard = async () => {
      try {
        const response = await fetch(
          `${API_URL}/api/purok/dashboard/?username=${encodeURIComponent(username)}`,
        );

        const data = await response.json();

        setDashboardData(data);
        setHouseholds(data.households || []);
      } catch (err) {
        console.error(err);
        setError("Failed to load dashboard data.");
      } finally {
        setLoading(false);
      }
    };

    fetchDashboard();
  }, [username]);

  const handleLogout = () => {
    sessionStorage.removeItem("geoaid_user");
    sessionStorage.removeItem("geoaid_role");
    sessionStorage.removeItem("geoaid_purok_page");
    sessionStorage.removeItem("geoaid_purok_tab");
    navigate("/");
  };

  const showToast = (message) => {
    setToast(message);
    window.setTimeout(() => setToast(null), 3200);
  };

  // Approve/Reject require confirmation first (see ConfirmModal below),
  // then persist via POST /api/purok/households/<id>/review/ so the
  // decision survives a page refresh instead of only living in state.
  const requestApprove = (id) => {
    const h = households.find((x) => x.id === id);
    setPendingAction({ id, type: "approve", familyName: h.family_name });
  };

  const requestReject = (id) => {
    const h = households.find((x) => x.id === id);
    setPendingAction({ id, type: "reject", familyName: h.family_name });
  };

  const cancelPendingAction = () => {
    if (isReviewing) return;
    setPendingAction(null);
  };

  const confirmPendingAction = async () => {
    if (!pendingAction) return;
    setIsReviewing(true);

    try {
      const response = await fetch(
        `${API_URL}/api/purok/households/${pendingAction.id}/review/`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: pendingAction.type, username }),
        },
      );

      const data = await response.json().catch(() => ({}));

      if (!response.ok || !data.success) {
        showToast(
          data.message || "Could not update this household. Please try again.",
        );
        return;
      }

      setHouseholds((prev) =>
        prev.map((h) =>
          h.id === pendingAction.id ? { ...h, status: data.status } : h,
        ),
      );
      setExpandedId(null);
      showToast(
        pendingAction.type === "approve"
          ? `${pendingAction.familyName} Family approved and forwarded to Barangay Staff`
          : `${pendingAction.familyName} Family flagged for info issues`,
      );
    } catch (err) {
      console.error(err);
      showToast(
        "Unable to connect to the server. Make sure the Django backend is running.",
      );
    } finally {
      setIsReviewing(false);
      setPendingAction(null);
    }
  };

  const toggleExpand = (id) => {
    setExpandedId((current) => (current === id ? null : id));
  };

  const { title, subtitle } = sectionInfo(barangay)[activeItem];

  if (loading) {
    return (
      <div className="dashboard-page">
        <div className="loading-container">
          <h2>Loading Dashboard...</h2>
        </div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="dashboard-page">
        <div className="error-container">
          <h2>{error}</h2>
        </div>
      </div>
    );
  }

  const counts = {
    pending: households.filter((h) => h.status === "pending").length,
    approved: households.filter((h) => h.status === "approved").length,
    rejected: households.filter((h) => h.status === "rejected").length,
  };

  const visibleHouseholds = households.filter((h) => h.status === activeTab);

  return (
    <div className="dashboard-page">
      <Sidebar
        role="Purok President Portal"
        navItems={navItems}
        badges={{ "Household Registration": counts.pending }}
        activeItem={activeItem}
        onNavItemClick={setActiveItem}
      />

      <div className="dashboard-main">
        <header className="dashboard-header">
          <div>
            <h1>{title}</h1>
            <p>{subtitle}</p>
          </div>
          <div className="header-actions">
            {dashboardData?.flood_advisory && (
              <span className="advisory-badge">Flood advisory active</span>
            )}
            <span className="user-badge">Signed in as {username}</span>
            <button type="button" className="logout-btn" onClick={handleLogout}>
              Logout
            </button>
          </div>
        </header>

        {activeItem === "Dashboard" && (
          <>
            <section className="stats-grid">
              <article className="stat-card stat-warning">
                <span className="stat-value">{counts.pending}</span>
                <span className="stat-label">Pending Review</span>
              </article>

              <article className="stat-card stat-success">
                <span className="stat-value">{counts.approved}</span>
                <span className="stat-label">Approved This Event</span>
              </article>

              <article className="stat-card stat-danger">
                <span className="stat-value">{counts.rejected}</span>
                <span className="stat-label">Rejected</span>
              </article>

              <article className="stat-card stat-info">
                <span className="stat-value">
                  {dashboardData?.total_households ?? 0}
                </span>
                <span className="stat-label">
                  Total {dashboardData?.purok} Households
                </span>
              </article>
            </section>

            <section className="content-grid">
              <article className="panel">
                <h2>Your role</h2>
                <p className="panel-note">
                  Review household registrations from {dashboardData?.purok},{" "}
                  {dashboardData?.barangay}. Verify that household info and
                  member details are accurate, then approve to forward to
                  Barangay Staff for final confirmation.
                </p>
                {dashboardData?.unregistered_households > 0 && (
                  <p className="panel-note">
                    {dashboardData.unregistered_households} households in your
                    Purok are still unregistered.
                  </p>
                )}
              </article>

              <article className="panel">
                <h2>Purok Route to Evacuation</h2>
                {dashboardData?.purok_info &&
                (dashboardData.purok_info.route_description ||
                  dashboardData.purok_info.route_distance ||
                  dashboardData.purok_info.estimated_time) ? (
                  <>
                    {dashboardData.purok_info.route_description && (
                      <p className="panel-note">
                        {dashboardData.purok_info.route_description}
                      </p>
                    )}
                    <p className="panel-note">
                      Distance: {dashboardData.purok_info.route_distance || "—"}{" "}
                      · Estimated time:{" "}
                      {dashboardData.purok_info.estimated_time || "—"}
                    </p>
                  </>
                ) : (
                  <p className="panel-note">
                    No route has been set for{" "}
                    {dashboardData?.purok || "this purok"} yet. It can be added
                    in the admin site under Puroks.
                  </p>
                )}
              </article>

              <article className="panel">
                <h2>Quick Actions</h2>
                <div className="action-grid">
                  <button
                    type="button"
                    className="action-btn"
                    onClick={() => setActiveItem("Household Registration")}
                  >
                    Review Pending Registrations
                  </button>
                  <button
                    type="button"
                    className="action-btn"
                    onClick={() => setActiveItem("Reports")}
                  >
                    Generate Report
                  </button>
                </div>
              </article>
            </section>
          </>
        )}

        {activeItem === "Household Registration" && (
          <section className="panel">
            <div className="subtabs">
              {["pending", "approved", "rejected"].map((tab) => (
                <button
                  key={tab}
                  type="button"
                  className={`subtab ${activeTab === tab ? "active" : ""}`}
                  onClick={() => setActiveTab(tab)}
                >
                  {tab === "pending"
                    ? "Pending Review"
                    : tab === "approved"
                      ? "Approved"
                      : "Rejected"}{" "}
                  ({counts[tab]})
                </button>
              ))}
            </div>

            <div className="household-list">
              {visibleHouseholds.length === 0 && (
                <p className="empty-state">No households in this list yet.</p>
              )}
              <Paginated items={visibleHouseholds} resetKey={activeTab}>
                {(pageHouseholds) => (
                  <>
                    {pageHouseholds.map((h) => (
                      <HouseholdCard
                        key={h.id}
                        household={h}
                        expanded={expandedId === h.id}
                        onToggle={toggleExpand}
                        onApprove={requestApprove}
                        onReject={requestReject}
                      />
                    ))}
                  </>
                )}
              </Paginated>
            </div>
          </section>
        )}

        {activeItem === "Reports" && (
          <section className="content-grid">
            <article className="panel">
              <h2>Generate Report</h2>
              <form
                onSubmit={handleGenerateReport}
                style={{ display: "grid", gap: 14 }}
              >
                {reportFormError && (
                  <p style={{ color: "#b42318", margin: 0 }}>
                    {reportFormError}
                  </p>
                )}

                <div
                  style={{
                    display: "grid",
                    gridTemplateColumns: "1fr 1fr",
                    gap: 14,
                  }}
                >
                  <div style={{ display: "grid", gap: 6 }}>
                    <label htmlFor="report_date_from">Date From</label>
                    <input
                      id="report_date_from"
                      type="date"
                      value={reportForm.date_from}
                      max={reportForm.date_to || undefined}
                      onChange={(e) =>
                        handleReportFieldChange("date_from", e.target.value)
                      }
                    />
                  </div>
                  <div style={{ display: "grid", gap: 6 }}>
                    <label htmlFor="report_date_to">Date To</label>
                    <input
                      id="report_date_to"
                      type="date"
                      value={reportForm.date_to}
                      min={reportForm.date_from || undefined}
                      onChange={(e) =>
                        handleReportFieldChange("date_to", e.target.value)
                      }
                    />
                  </div>
                </div>

                <div style={{ display: "grid", gap: 6 }}>
                  <label htmlFor="report_title">Title</label>
                  <input
                    id="report_title"
                    type="text"
                    value={reportForm.title}
                    onChange={(e) =>
                      handleReportFieldChange("title", e.target.value)
                    }
                    placeholder="e.g. Weekly Relief & Vulnerability Report"
                  />
                </div>

                <div style={{ display: "grid", gap: 6 }}>
                  <label htmlFor="report_content">Content</label>
                  <textarea
                    id="report_content"
                    rows={5}
                    value={reportForm.content}
                    onChange={(e) =>
                      handleReportFieldChange("content", e.target.value)
                    }
                    placeholder="Summarize the situation, relief activity, or disaster monitoring findings…"
                  />
                </div>

                <div>
                  <button
                    type="submit"
                    className="action-btn"
                    disabled={isSubmittingReport}
                  >
                    {isSubmittingReport
                      ? "Preparing PDF…"
                      : "Generate PDF Report"}
                  </button>
                </div>
              </form>
            </article>
          </section>
        )}
      </div>

      {toast && <div className="toast">{toast}</div>}
      <ConfirmModal
        action={pendingAction}
        onConfirm={confirmPendingAction}
        onCancel={cancelPendingAction}
        isSubmitting={isReviewing}
      />
    </div>
  );
}

export default PurokDashboard;
