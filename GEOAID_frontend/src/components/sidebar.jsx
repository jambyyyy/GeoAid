import cityLogo from "../assets/images/logo.jpg";
import "./sidebar.css";

// `badges` maps a nav item name to a count, e.g. { "Reports": 3 }.
// A badge is only shown when its count is greater than 0.
function Sidebar({ role, navItems, activeItem, onNavItemClick, badges = {} }) {
  return (
    <aside className="dashboard-sidebar">
      <div className="sidebar-brand">
        <img src={cityLogo} alt="City of Iligan" className="sidebar-logo" />
        <div>
          <span className="sidebar-title">
            Geo<span className="accent">Aid</span>
          </span>
          <span className="sidebar-subtitle">{role}</span>
        </div>
      </div>

      <nav className="sidebar-nav">
        {navItems.map((item) => (
          <button
            key={item}
            type="button"
            className={`nav-item ${item === activeItem ? "active" : ""}`}
            onClick={() => onNavItemClick && onNavItemClick(item)}
          >
            <span className="nav-label">{item}</span>
            {Number(badges[item]) > 0 && (
              <span
                className="nav-badge"
                aria-label={`${badges[item]} pending`}
              >
                {badges[item] > 99 ? "99+" : badges[item]}
              </span>
            )}
          </button>
        ))}
      </nav>
    </aside>
  );
}

export default Sidebar;
