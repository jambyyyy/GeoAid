from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Max, Q, Sum, F, ProtectedError, RestrictedError
from django.http import JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import csrf_exempt
from zoneinfo import ZoneInfo
import json
import uuid

from .models import (
    Household, FamilyMember, EvacuationCenter, Attendance, Donation, Barangay,
    EvacuationRoute, ReliefStock, ReliefDistribution,
    goods_label, GOODS_TYPES, DisasterType, Report,
    VulnerabilityProfile, sync_vulnerability_profile, priority_from_flags, Purok,
    PackComponent, DEFAULT_UNITS, PACK_TYPES, InventoryMovement,
)
from . import routing
import re
import io
from xml.sax.saxutils import escape
from django.http import HttpResponse
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (
    BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle,
    KeepTogether,
)

# Explicit conversion to Philippine time — done here rather than relying
# solely on settings.py's TIME_ZONE, so attendance timestamps display
# correctly in PH time (UTC+8) even if the server itself runs in UTC or
# another zone. Datetimes are still stored as timezone-aware UTC in the
# database either way (Django/timezone.now() default) — only the display
# formatting below is affected.
PH_TZ = ZoneInfo("Asia/Manila")


def _to_ph(dt):
    """Converts an aware datetime to Philippine time, or returns None."""
    if not dt:
        return None
    return timezone.localtime(dt, PH_TZ)


def _format_ph(dt, fmt="%b %d, %Y %I:%M %p"):
    """Formats a datetime in Philippine time. Returns '' if dt is None."""
    ph = _to_ph(dt)
    return ph.strftime(fmt) if ph else ""


def _cors_preflight():
    response = JsonResponse({})
    response["Access-Control-Allow-Origin"] = "*"
    response["Access-Control-Allow-Headers"] = "Content-Type"
    response["Access-Control-Allow-Methods"] = "POST, GET, OPTIONS"
    return response


# Maps a user's Django group name (lowercased) to the role code the
# frontend uses ("barangay", "cswd", "drrm", "purok"). Add/adjust
# entries here to match whatever your actual group names are.
GROUP_ROLE_MAP = {
    "barangay staff": "barangay",
    "barangay": "barangay",
    "cswd": "cswd",
    "cswd personnel": "cswd",
    "drrm officer": "drrm",
    "drrm": "drrm",
    "purok president": "purok",
    "purok": "purok",
}


def _match_barangay(value):
    """Match free text against the Barangay table, case-insensitively.
    Returns the canonical barangay name (e.g. 'Abuno'), or '' if no match."""

    value = (value or "").strip().lower()
    for name in Barangay.objects.values_list("barangay_name", flat=True):
        if name.lower() == value:
            return name
    return ""


def _barangay_for_username(username):
    """Looks up a staff username's Django user and matches their First
    Name (Django admin > Users) against the Barangay table.
    This is how a Purok President's dashboard gets scoped to their own
    barangay — using only the username the frontend already has in
    sessionStorage, so no extra login-page wiring is needed."""

    username = (username or "").strip()
    if not username:
        return ""
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        return ""
    return _match_barangay(user.first_name)


def _purok_for_username(username, barangay=None):
    """Looks up a staff username's Django user and matches their Last
    Name (Django admin > Users) against the purok/zone list for their
    barangay. Mirrors _barangay_for_username, but for the purok a
    Purok President account is scoped to (set by
    `create_purok_presidents`). Returns '' if the account isn't
    scoped to a specific purok (e.g. legacy accounts created before
    per-purok scoping)."""

    username = (username or "").strip()
    if not username:
        return ""
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        return ""

    barangay = barangay or _match_barangay(user.first_name)
    if not barangay:
        return ""

    last_name = (user.last_name or "").strip().lower()
    if not last_name:
        return ""

    for purok in Purok.options().get(barangay, []):
        if purok.strip().lower() == last_name:
            return purok
    return ""


@csrf_exempt
def login_user(request):

    # Handle CORS preflight
    if request.method == "OPTIONS":
        response = JsonResponse({})
        response["Access-Control-Allow-Origin"] = "*"
        response["Access-Control-Allow-Headers"] = "Content-Type"
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        return response

    if request.method != "POST":
        return JsonResponse(
            {"message": "POST request required"},
            status=405
        )

    try:
        data = json.loads(request.body)

        username = data.get("username")
        password = data.get("password")
        submitted_role = (data.get("role") or "").strip().lower()

        user = authenticate(
            username=username,
            password=password
        )

        if user:

            # Determine the user's ACTUAL role from their Django group.
            # This is the source of truth — never trust the role sent
            # by the client on its own.
            groups = user.groups.all()

            actual_role = ""

            if groups.exists():
                group_name = groups.first().name.strip().lower()
                actual_role = GROUP_ROLE_MAP.get(group_name, "")

            if not actual_role:
                return JsonResponse({
                    "success": False,
                    "message": "This account is not assigned to a recognized role."
                }, status=403)

            if submitted_role and submitted_role != actual_role:
                return JsonResponse({
                    "success": False,
                    "message": "This account is not registered under the selected role."
                }, status=403)

            barangay_assignment = ""
            purok_assignment = ""
            if actual_role == "purok":
                # Barangay is stored on the user's First Name field, and
                # (for accounts created via `create_purok_presidents`)
                # the specific purok/zone is stored on Last Name — both
                # in Django admin > Users. A Purok President can still
                # log in even if these aren't set yet.
                barangay_assignment = _match_barangay(user.first_name)
                purok_assignment = _purok_for_username(user.username, barangay_assignment)

            response_payload = {
                "success": True,
                "username": user.username,
                "role": actual_role,
            }
            if actual_role == "purok":
                response_payload["barangay"] = barangay_assignment
                response_payload["purok"] = purok_assignment

            return JsonResponse(response_payload)

        return JsonResponse({
            "success": False,
            "message": "Invalid username or password"
        }, status=401)

    except Exception as e:
        return JsonResponse({
            "success": False,
            "message": str(e)
        }, status=500)


def _id_photo_url(member):
    """Relative URL of a family member's ID photo, or None. The dashboards
    prefix their API host. Only the Purok and Barangay payloads include it."""
    try:
        return member.id_photo.url if member.id_photo else None
    except Exception:
        return None


def _serialize_households(households_qs, include_id_photo=False):
    """Shared household -> JSON shape used by every staff dashboard
    (Purok, Barangay, CSWD, DRRM) so a resident's registration renders
    identically everywhere it appears. The ID photo is sensitive, so it is
    only added when include_id_photo=True (Barangay dashboard)."""

    households_list = list(households_qs)
    household_ids = [h.id for h in households_list]

    # One query for every household's currently-present Attendance
    # records (not one query per household), then grouped in Python.
    present_by_household = {}
    for a in (
        Attendance.objects
        .filter(household_id__in=household_ids, attendance_status="Present")
        .select_related("family_member", "evacuation_center")
    ):
        present_by_household.setdefault(a.household_id, []).append(a)

    households = []
    for h in households_list:
        flags = set()
        member_payload = []

        for m in h.family_members.all():
            tag = None
            if m.is_pwd:
                flags.add("PWD")
                tag = f"PWD - {m.pwd_detail}" if m.pwd_detail else "PWD"
            if m.is_pregnant:
                flags.add("Pregnant")
                tag = f"Pregnant - {m.pregnant_detail}" if m.pregnant_detail else "Pregnant"
            if m.is_elderly:
                flags.add("Elderly")
            if m.is_child_under5:
                flags.add("Child<5")

            member_payload.append({
                "name": m.full_name,
                "relation": m.relation,
                "age": m.age,
                "tag": tag,
                **({"id_photo": _id_photo_url(m)} if include_id_photo else {}),
            })

        # Priority classification from vulnerability flags. This is a
        # starting point, not a formula from a fixed spec — PWD/Pregnant
        # count double since those usually need more direct assistance
        # than the other groups. Weights live in models.py.
        # Same formula that VulnerabilityProfile stores (see models.py).
        priority_score, priority_level = priority_from_flags(flags)

        present_records = present_by_household.get(h.id, [])
        checked_in = len(present_records) > 0
        # Assumes one evacuation center per check-in event (a household
        # doesn't split across centers) — takes the first record's center.
        checked_in_center = present_records[0].evacuation_center.name if present_records else None
        checked_in_members = [a.family_member.full_name for a in present_records]

        households.append({
            "id": h.household_code,
            "family_name": h.full_name.split(" ")[-1] if h.full_name else "Household",
            "flags": sorted(flags),
            "address": h.address_line or "Address not provided",
            "purok": h.purok or "—",
            "barangay": h.barangay or "—",
            "gps_lat": h.gps_lat,
            "gps_lng": h.gps_lng,
            "submitted": _format_ph(h.created_at, "%b %d, %Y · %I:%M %p"),
            "status": h.status,
            "members": member_payload,
            "priority_score": priority_score,
            "priority_level": priority_level,
            "checked_in": checked_in,
            "checked_in_center": checked_in_center,
            "checked_in_members": checked_in_members,
        })

    return households


def _priority_beneficiary_counts(households_qs):
    """Aggregate vulnerability counts (senior citizens, PWD, pregnant,
    children<5) across every FamilyMember in the given Household
    queryset. Shared by CSWD (city-wide) and DRRM (city-wide) dashboards."""

    members = FamilyMember.objects.filter(household__in=households_qs)
    return {
        "senior_citizens": members.filter(age__gte=60).count(),
        "pwd": members.filter(is_pwd=True).count(),
        "pregnant": members.filter(is_pregnant=True).count(),
        "children": members.filter(age__lt=5).count(),
    }


def _household_priorities(household_ids):
    """{household_id: {"flags": [...], "priority_score": n, "priority_level": "High"}}
    from the members' vulnerability flags — the same formula as
    VulnerabilityProfile (models.priority_from_flags). One query for all
    households."""
    flag_sets = {hid: set() for hid in household_ids}
    for m in FamilyMember.objects.filter(household_id__in=household_ids):
        fl = flag_sets[m.household_id]
        if m.is_pwd:
            fl.add("PWD")
        if m.is_pregnant:
            fl.add("Pregnant")
        if m.is_elderly:
            fl.add("Elderly")
        if m.is_child_under5:
            fl.add("Child<5")
    out = {}
    for hid, fl in flag_sets.items():
        score, level = priority_from_flags(fl)
        out[hid] = {"flags": sorted(fl), "priority_score": score, "priority_level": level}
    return out


def _center_household_stats(center_ids):
    """For each evacuation center id: the households currently checked in
    (Attendance status 'Present'), with how many of their members are
    present. Returns {center_id: [ {household_code, family_name,
    barangay, purok, members_present}, ... ]} — the CSWD "households in
    this evacuation center" view."""

    by_center = {}
    rows = (
        Attendance.objects
        .filter(evacuation_center_id__in=center_ids, attendance_status="Present")
        .select_related("household")
    )
    for a in rows:
        hh = by_center.setdefault(a.evacuation_center_id, {})
        entry = hh.setdefault(a.household_id, {
            "household_code": a.household.household_code,
            "family_name": (a.household.full_name.split(" ")[-1] if a.household.full_name else a.household.household_code),
            "barangay": a.household.barangay,
            "purok": a.household.purok,
            "members_present": 0,
        })
        entry["members_present"] += 1

    # Vulnerability priority for every household inside a center, and the
    # list ordered most-vulnerable first so they are served first.
    all_ids = {hid for hh in by_center.values() for hid in hh}
    prio = _household_priorities(all_ids)
    result = {}
    for cid, hh in by_center.items():
        for hid, entry in hh.items():
            entry.update(prio.get(hid, {"flags": [], "priority_score": 0, "priority_level": "Low"}))
        result[cid] = sorted(
            hh.values(), key=lambda e: (-e["priority_score"], e["family_name"])
        )
    return result


def _households_in_center(center):
    """Number of distinct households currently checked in at a center."""
    return (
        Attendance.objects
        .filter(evacuation_center=center, attendance_status="Present")
        .values("household_id").distinct().count()
    )


def _barangay_relief_overview(centers_payload):
    """One row per barangay for the CSWD Relief Distribution tab: its
    evacuation center(s), how many households are inside them, how many
    confirmed households the barangay has, and the barangay's relief
    release totals (cancelled releases ignored)."""

    registered = {
        row["barangay"]: row["n"]
        for row in (
            Household.objects.filter(registration_complete=True, status="confirmed")
            .values("barangay").annotate(n=Count("id"))
        )
    }

    releases = {}
    for r in (
        ReliefDistribution.objects
        .filter(household__isnull=True, barangay__isnull=False)
        .exclude(claim_status="cancelled")
        .select_related("barangay")
        .order_by("-distribution_date", "-id")
    ):
        releases.setdefault(r.barangay.barangay_name, []).append(r)

    centers_by_barangay = {}
    for c in centers_payload:
        centers_by_barangay.setdefault(c["barangay"], []).append(c)

    names = list(Barangay.objects.order_by("barangay_name").values_list("barangay_name", flat=True))
    overview = []
    for name in names:
        recs = releases.get(name, [])
        centers = centers_by_barangay.get(name, [])
        claimed = [r for r in recs if r.claim_status == "claimed"]
        if any(r.claim_status == "ready" for r in recs):
            status = "Ready for Pickup"
        elif any(r.claim_status in ("processing", "pending") for r in recs):
            status = "Processing"
        elif claimed:
            status = "Received by Barangay"
        else:
            status = "Not Yet Given"
        last = recs[0] if recs else None
        overview.append({
            "barangay": name,
            "evacuation_centers": centers,
            "households_in_evacuation": sum(c["households_in_center"] for c in centers),
            "members_in_evacuation": sum(c["members_in_center"] for c in centers),
            "registered_households": registered.get(name, 0),
            "relief_status": status,
            "releases": len(recs),
            "quantity_released": sum(r.quantity_given for r in recs),
            "last_goods": last.get_goods_type_display() if last else "",
            "last_quantity": last.quantity_given if last else 0,
            "last_date": _format_ph(last.distribution_date, "%b %d, %Y") if last else "",
        })
    return overview


@csrf_exempt
def cswd_dashboard(request):
    """City-wide CSWD view of every household that has cleared the full
    Purok President -> Barangay Staff review chain (status='confirmed').
    Relief releases are made per barangay (to its evacuation center) and
    backed by ReliefDistribution, and current
    relief-goods stock (the four pack types) by ReliefStock — see
    cswd_record_relief and cswd_add_relief_stock below. Donations are
    backed by the Donation model (CSWD logs each drop-off themselves
    from the Donations tab — see cswd_add_donation below)."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    confirmed_qs = (
        Household.objects
        .filter(registration_complete=True, status="confirmed")
        .prefetch_related("family_members")
        .order_by("-created_at")
    )

    priority = _priority_beneficiary_counts(confirmed_qs)
    priority_cases = confirmed_qs.filter(
        Q(family_members__is_pwd=True)
        | Q(family_members__is_pregnant=True)
        | Q(family_members__age__gte=60)
        | Q(family_members__age__lt=5)
    ).distinct().count()

    # Recent relief releases, newest first — replaces the old placeholder
    # that just listed every confirmed household as "Registered".
    relief_qs = (
        ReliefDistribution.objects
        .select_related("household", "disaster_type", "evacuation_center", "barangay")
        .order_by("-distribution_date")[:50]
    )
    relief_distribution = []
    for r in relief_qs:
        if r.household:  # legacy per-household release
            barangay = r.household.barangay or "Unspecified"
            target = (r.household.full_name.split(" ")[-1] + " Family") if r.household.full_name else r.household.household_code
        else:
            barangay = r.barangay.barangay_name if r.barangay else "Unspecified"
            target = f"Brgy. {barangay}"
        relief_distribution.append({
            "id": r.id,
            "household_code": r.household.household_code if r.household else "",
            "household": target,
            "barangay": barangay,
            "evacuation_center": r.evacuation_center.name if r.evacuation_center else "",
            "households_served": r.households_served,
            "goods_type": r.get_goods_type_display(),
            "quantity": r.quantity_given,
            "status": r.get_claim_status_display(),
            "claim_status": r.claim_status,
            "tracking_number": r.tracking_number,
            "remarks": r.remarks,
            "date": _format_ph(r.distribution_date, "%b %d, %Y"),
            "claimed_at": _format_ph(r.claimed_at, "%b %d, %Y %I:%M %p"),
        })

    # Current relief-goods stock — what's actually left in storage.
    # `relief_stock` is what can be released to barangays (the four pack
    # types: rice / canned goods / food / medicine / water pack); `inventory` is every
    # item CSWD stores (rice in kg, canned goods in pcs, ...), and
    # `pack_recipe` is what goes into one pack of each pack type.
    _ensure_builtin_stock()
    relief_stock = [
        _stock_payload(s)
        for s in sorted(
            (s for s in ReliefStock.objects.all() if s.goods_type.lower() in CURRENT_PACK_TYPES),
            key=lambda s: CURRENT_PACK_TYPES.index(s.goods_type.lower()),
        )
    ]
    inventory, pack_recipe, pack_max = _inventory_overview()

    from .models import DisasterType

    donations_qs = Donation.objects.select_related("disaster_type").all()
    donation_records = [
        {
            "id": d.id,
            "donor_name": d.donor_name,
            "contact_num": d.contact_num,
            "goods_type": d.goods_type,
            "quantity": d.quantity,
            "unit": d.unit,
            "donation_date": d.donation_date.strftime("%b %d, %Y") if d.donation_date else "",
            "status": d.status,
            "disaster_type": d.disaster_type.disaster_type_name if d.disaster_type else "",
        }
        for d in donations_qs
    ]

    disaster_types = [
        {"id": dt.id, "name": dt.disaster_type_name, "status": dt.status}
        for dt in DisasterType.objects.order_by("-start_date", "disaster_type_name")
    ]

    all_centers = list(EvacuationCenter.objects.all().order_by("barangay", "name"))
    present_by_center = _center_household_stats([c.id for c in all_centers])
    centers_payload = []
    for c in all_centers:
        present = present_by_center.get(c.id, [])
        centers_payload.append({
            "id": c.id,
            "name": c.name,
            "barangay": c.barangay,
            "occupancy": f"{c.current_occupancy} / {c.capacity}",
            "occupancy_pct": round((c.current_occupancy / c.capacity) * 100) if c.capacity else 0,
            "status": c.status,
            # Households / people currently checked in at this center.
            "households_in_center": len(present),
            "members_in_center": sum(h["members_present"] for h in present),
            "households": sorted(present, key=lambda h: h["family_name"]),
        })

    data = {
        "total_households": confirmed_qs.count(),
        "priority_cases": priority_cases,
        # Total packs handed out across every release on record (not
        # what's left — that's relief_stock below).
        # Barangay batches + legacy direct releases only — what barangays
        # later hand out to households is part of those batches, so it is
        # not counted again here.
        "relief_released": (
            ReliefDistribution.objects.filter(Q(household__isnull=True) | Q(barangay__isnull=True))
            .exclude(claim_status="cancelled")
            .aggregate(total=Sum("quantity_given"))["total"] or 0
        ),
        "donations": donations_qs.count(),

        "relief_distribution": relief_distribution,
        "relief_stock": relief_stock,
        "inventory": inventory,
        "inventory_history": _inventory_history(),
        "pack_recipe": pack_recipe,
        "pack_max": pack_max,
        # Pack Builder: one section per pack type.
        "pack_types": _pack_type_options(),
        "priority_beneficiaries": priority,
        "donation_records": donation_records,
        "disaster_types": disaster_types,
        # Sourced from the Barangay table (Django admin > Barangays), not
        # hardcoded — lets the "All Barangays" filter on the CSWD panel
        # stay in sync with whatever barangays actually exist.
        "barangays": list(Barangay.objects.order_by("barangay_name").values_list("barangay_name", flat=True)),

        "evacuation_centers": centers_payload,
        # One row per barangay: its evacuation center(s), households
        # currently inside them, and the barangay's relief status.
        "barangay_relief": _barangay_relief_overview(centers_payload),

        "households": _serialize_households(confirmed_qs),
    }

    return JsonResponse(data)


RICE_MAX_PER_PACK = 10  # kg of rice allowed in one pack


def _whole_quantity(value, *, allow_zero=False):
    """Return a validated whole-number stock quantity; reject decimals and booleans."""
    raw = str(value).strip()
    if isinstance(value, bool) or len(raw) > 12 or not re.fullmatch(r"[0-9]+", raw):
        return None
    number = int(raw)
    if number > 2_147_483_647 or number < (0 if allow_zero else 1):
        return None
    return number



def _clean_goods_name(text):
    """Normalises a RELEASE goods type to one of the four pack types
    (case/space insensitive). Returns "" for anything else, so callers can
    reject it. Only packs can be released to barangays; individual
    inventory items leave storage by being assembled into packs."""
    name = " ".join((text or "").split()).lower()
    return name if name in CURRENT_PACK_TYPES else ""


def _clean_item_name(text):
    """Collapses spaces in an inventory item name (keeps the case typed)."""
    return " ".join((text or "").split())


def _inventory_item_name(text):
    """Name of an EXISTING inventory item (case-insensitive), lowercased
    as stored, or "" when no such item exists yet."""
    name = _clean_item_name(text)
    if not name:
        return ""
    stock = ReliefStock.objects.filter(goods_type__iexact=name).first()
    return stock.goods_type if stock else ""


def _clean_unit(text):
    return " ".join((text or "").split()).lower()[:20]


def _ensure_builtin_stock():
    """The four active pack types (rice / food / medicine / water) and the
    rice item (always counted in kg) always exist."""
    # Do not create a NEW canned-only pack row on every dashboard load.
    # Pre-existing rows remain untouched for historical accuracy.
    for g in CURRENT_PACK_TYPES:
        stock = ReliefStock.objects.filter(goods_type__iexact=g).first()
        if stock is None:
            ReliefStock.objects.create(goods_type=g, quantity=0, unit=DEFAULT_UNITS[g])
        elif stock.unit != DEFAULT_UNITS[g]:
            stock.unit = DEFAULT_UNITS[g]
            stock.save(update_fields=["unit"])
    # Items without a "good for" pack yet (or tagged by the old category
    # system) get one guessed from their name. A pack CSWD chose is never
    # changed here.
    for s in ReliefStock.objects.exclude(goods_type__in=list(GOODS_TYPES)):
        if s.category in GOODS_TYPES:
            continue
        new = _guess_good_for(s.goods_type) or _LEGACY_GOOD_FOR.get(s.category, "")
        if new and new != s.category:
            s.category = new
            s.save(update_fields=["category"])

    rice = ReliefStock.objects.filter(goods_type__iexact="rice").first()
    if rice is None:
        ReliefStock.objects.create(goods_type="rice", quantity=0, unit="kg", category="rice pack")
    elif rice.unit != "kg" or not _good_for(rice):
        rice.unit = "kg"
        rice.category = "rice pack"
        rice.save(update_fields=["unit", "category"])


def _component_pack_type(component):
    """Return the current recipe category; legacy canned recipes belong to food."""
    if component.pack_type == "canned goods pack":
        return "food pack"
    return component.pack_type if component.pack_type in GOODS_TYPES else "food pack"


# The separate canned pack is retained in GOODS_TYPES only for stock/history
# compatibility. New packing combines canned ingredients with other food.
CURRENT_PACK_TYPES = tuple(g for g in GOODS_TYPES if g != "canned goods pack")


def _pack_type_options():
    return [{"value": g, "label": goods_label(g)} for g in CURRENT_PACK_TYPES]


# Keywords used to suggest which pack an item is good for from its name.
# Canned goods (sardines, corned beef, beef loaf...) and noodles all go
# into the same Food Pack.
_CANNED_WORDS = ("sardine", "corned beef", "beef loaf", "meat loaf", "meatloaf", "tuna", "mackerel",
                 "canned", "vienna", "luncheon", "spam", "liver spread", "pork and beans", "bangus",
                 "century", "argentina", "555", "ligo", "mega sardines")
_MEDICINE_WORDS = ("medicine", "paracetamol", "biogesic", "tablet", "capsule", "syrup", "vitamin",
                   "antibiotic", "amoxicillin", "bandage", "first aid", "alcohol", "mask", "oresol",
                   "betadine", "gauze", "povidone")
_FOOD_WORDS = ("noodle", "canton", "pancit", "instant", "biscuit", "cracker", "coffee", "sugar", "salt",
               "cooking oil", "milk", "cereal", "oat", "bread", "egg", "soy sauce", "vinegar", "cup")


def _guess_good_for(name):
    n = (name or "").strip().lower()
    if not n:
        return ""
    if n == "rice" or n.startswith("rice "):
        return "rice pack"
    if any(w in n for w in _CANNED_WORDS):
        return "food pack"
    if any(w in n for w in _MEDICINE_WORDS):
        return "medicine pack"
    if "water" in n:
        return "water pack"
    if any(w in n for w in _FOOD_WORDS):
        return "food pack"
    return ""


_LEGACY_GOOD_FOR = {"rice": "rice pack", "canned_noodles": "food pack", "medicine": "medicine pack", "water": "water pack"}


def _good_for(stock):
    """The active pack category for an ingredient (including legacy tags)."""
    if stock.goods_type.lower() in PACK_TYPES:
        return ""
    cat = (stock.category or "").strip().lower()
    if cat == "canned goods pack":
        return "food pack"
    return cat if cat in CURRENT_PACK_TYPES else _LEGACY_GOOD_FOR.get(cat, "")


def _clean_good_for(value):
    value = (value or "").strip().lower()
    if value == "canned goods pack":
        return "food pack"  # Accept old clients without making a separate pack.
    return value if value in CURRENT_PACK_TYPES else ""


def _stock_payload(s):
    good_for = _good_for(s)
    return {
        "id": s.id,
        "goods_type": s.goods_type,
        "label": s.get_goods_type_display(),
        "unit": s.unit,
        "quantity": s.quantity,
        "is_pack": s.goods_type.lower() in PACK_TYPES,
        "good_for": good_for,
        "good_for_label": goods_label(good_for),
    }


def _inventory_overview():
    """(inventory, pack_recipe, pack_max): every stored item (pack types
    first), the recipe lines (each tagged with the pack type CSWD put the
    item into, with how many packs the current stock could still make),
    and pack_max, a dict of pack type -> how many packs of that type can be
    made from the current stock and recipe."""
    items = list(ReliefStock.objects.select_related("pack_component"))
    items.sort(key=lambda s: (
        GOODS_TYPES.index(s.goods_type.lower()) if s.goods_type.lower() in GOODS_TYPES else len(GOODS_TYPES),
        s.goods_type.lower(),
    ))
    # Items that already had stock before the history existed get one
    # "opening stock" row, so their totals and balances add up.
    have_history = set(InventoryMovement.objects.values_list("item_id", flat=True).distinct())
    for s in items:
        if s.id not in have_history and s.quantity > 0:
            InventoryMovement.objects.create(
                item=s, movement_type="in", reason="initial", quantity=s.quantity,
                balance_after=s.quantity, details="Opening stock (before history was recorded)",
                moved_at=s.updated_at or timezone.now(),
            )

    totals = {
        row["item_id"]: row
        for row in InventoryMovement.objects.values("item_id").annotate(
            total_in=Sum("quantity", filter=Q(movement_type="in")),
            total_out=Sum("quantity", filter=Q(movement_type="out")),
            last_in=Max("moved_at", filter=Q(movement_type="in")),
            last_out=Max("moved_at", filter=Q(movement_type="out")),
        )
    }

    inventory = []
    for s in items:
        comp = getattr(s, "pack_component", None) if hasattr(s, "pack_component") else None
        t = totals.get(s.id, {})
        inventory.append(dict(
            _stock_payload(s),
            in_pack=comp is not None,
            pack_type=_component_pack_type(comp) if comp is not None else "",
            total_stored=t.get("total_in") or 0,
            total_out=t.get("total_out") or 0,
            last_stored=_format_ph(t.get("last_in"), "%b %d, %Y") if t.get("last_in") else "",
            last_out=_format_ph(t.get("last_out"), "%b %d, %Y") if t.get("last_out") else "",
        ))

    recipe = []
    pack_max = {g: None for g in GOODS_TYPES}
    for c in PackComponent.objects.select_related("item"):
        pack_type = _component_pack_type(c)
        can_make = c.item.quantity // c.quantity_per_pack if c.quantity_per_pack else 0
        recipe.append({
            "id": c.id,
            "item_id": c.item_id,
            "goods_type": c.item.goods_type,
            "label": c.item.get_goods_type_display(),
            "unit": c.item.unit,
            "pack_type": pack_type,
            "quantity_per_pack": c.quantity_per_pack,
            "in_stock": c.item.quantity,
            "can_make": can_make,
        })
        cur = pack_max[pack_type]
        pack_max[pack_type] = can_make if cur is None else min(cur, can_make)
    return inventory, recipe, {g: (v or 0) for g, v in pack_max.items()}


def _log_movement(item, movement_type, reason, quantity, details="", username="", moved_at=None):
    """Writes one stock-ledger row. Call it AFTER item.quantity has been
    changed and saved, so balance_after is the new quantity on hand."""
    if not quantity or quantity <= 0:
        return
    InventoryMovement.objects.create(
        item=item,
        movement_type=movement_type,
        reason=reason,
        quantity=quantity,
        balance_after=item.quantity,
        details=(details or "")[:255],
        recorded_by=(username or "")[:100],
        moved_at=moved_at or timezone.now(),
    )


def _inventory_history(limit=500):
    """The most recent stock movements, newest first, for the Inventory tab."""
    reason_labels = dict(InventoryMovement.REASONS)
    rows = []
    for mv in InventoryMovement.objects.select_related("item")[:limit]:
        rows.append({
            "id": mv.id,
            "date": _format_ph(mv.moved_at, "%b %d, %Y"),
            "time": _format_ph(mv.moved_at, "%I:%M %p"),
            "item": mv.item.get_goods_type_display(),
            "unit": mv.item.unit,
            "direction": mv.movement_type,
            "reason": mv.reason,
            "reason_label": reason_labels.get(mv.reason, mv.reason),
            "quantity": mv.quantity,
            "balance_after": mv.balance_after,
            "details": mv.details,
            "recorded_by": mv.recorded_by,
        })
    return rows


def _stock_for_goods(goods_name, create=True, unit="pcs"):
    """Finds the storage row (ReliefStock) for a goods type, matching
    case-insensitively so "can goods" and "Can Goods" are one item. Creates
    a new row for a goods type that has never been stored before.
    Call inside transaction.atomic() so the row is locked."""
    stock = ReliefStock.objects.select_for_update().filter(goods_type__iexact=goods_name).first()
    if stock is None and create:
        stock = ReliefStock.objects.create(goods_type=goods_name, quantity=0, unit=unit)
    return stock


@csrf_exempt
def cswd_add_donation(request):
    """Lets CSWD staff log a donation drop-off themselves from the
    Donations tab. CSWD types the item name and picks the unit (pcs or kg;
    rice is always kg); the goods go straight into the inventory
    (ReliefStock) under that item name — a new item is created
    automatically the first time it is donated. For an item that already
    exists, its own unit is used."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    donor_name = (payload.get("donor_name") or "").strip()
    goods_type = _clean_item_name(payload.get("goods_type"))
    quantity = payload.get("quantity")
    status = (payload.get("status") or "pending").strip()
    unit = _clean_unit(payload.get("unit"))
    good_for = _clean_good_for(payload.get("good_for"))

    if not donor_name or not goods_type:
        return JsonResponse({"message": "Donor name and item are required."}, status=400)
    if len(goods_type) > 100:
        return JsonResponse({"message": "Item name is too long (100 characters max)."}, status=400)
    if goods_type.lower() in PACK_TYPES:
        return JsonResponse({"message": "Packs are made in the Pack Builder, not donated."}, status=400)

    quantity = _whole_quantity(quantity)
    if quantity is None:
        return JsonResponse({"message": "Enter a quantity of at least 1 whole unit before logging a donation."}, status=400)

    valid_statuses = dict(Donation.STATUS_CHOICES)
    if status not in valid_statuses:
        return JsonResponse({"message": f"Status must be one of: {', '.join(valid_statuses)}."}, status=400)

    donation_date_raw = payload.get("donation_date")  # expects "YYYY-MM-DD" from the <input type="date">
    if not donation_date_raw:
        return JsonResponse({"message": "Choose the donation date before saving."}, status=400)
    donation_date = parse_date(donation_date_raw) if isinstance(donation_date_raw, str) else None
    if not donation_date:
        return JsonResponse({"message": "Donation date must be in YYYY-MM-DD format."}, status=400)

    disaster_type = None
    disaster_type_id = payload.get("disaster_type_id")
    if disaster_type_id:
        from .models import DisasterType
        disaster_type = DisasterType.objects.filter(id=disaster_type_id).first()
        if not disaster_type:
            return JsonResponse({"message": "Selected disaster type was not found."}, status=400)

    # Goods that are logged here go straight into the inventory under the
    # item name that was typed, unless the donation is already
    # "distributed" (it has left storage) or has no quantity.
    # FIX: only a donation that is actually "received" is added to usable
    # inventory. A "pending" donation is recorded but NOT counted until it is
    # marked received (see cswd_finance_receive_donation); "distributed" has
    # already left storage and is never counted.
    stored = status == "received" and quantity > 0
    existing = ReliefStock.objects.filter(goods_type__iexact=goods_type).first()

    if existing:
        if not _good_for(existing) and not good_for:
            return JsonResponse({"message": "Choose which relief pack the donated item is good for."}, status=400)
        # Existing item: its own unit wins. Reject a clashing unit
        # rather than silently adding kg to a pcs count.
        goods_name = existing.goods_type
        unit = existing.unit
        if payload.get("unit") and _clean_unit(payload.get("unit")) != existing.unit:
            return JsonResponse({
                "message": f"\"{goods_name}\" is counted in {existing.unit} in the inventory, not {_clean_unit(payload.get('unit'))}.",
            }, status=400)
    else:
        goods_name = goods_type.lower()
        if unit not in ("pcs", "kg"):
            return JsonResponse({"message": "Choose pieces (pcs) or kg as the unit."}, status=400)
        if goods_name == "rice":
            unit = "kg"
            good_for = good_for or "rice pack"
        if not good_for:
            return JsonResponse({"message": "Choose which pack this item is good for (rice, food, medicine or water pack)."}, status=400)

    stock = None
    with transaction.atomic():
        donation = Donation.objects.create(
            donor_name=donor_name,
            contact_num=(payload.get("contact_num") or "").strip(),
            goods_type=goods_name,
            quantity=quantity,
            unit=unit,
            donation_date=donation_date,
            status=status,
            disaster_type=disaster_type,
            stock_counted=stored,
        )

        # The item is created in the inventory even for a donation that
        # is not stored yet, so it shows up in the Pack Builder's lists.
        stock = _stock_for_goods(goods_name, unit=unit)
        if good_for and not _good_for(stock):
            stock.category = good_for
        if stored:
            stock.quantity += quantity
        stock.save()
        if stored:
            _log_movement(
                stock, "in", "donation", quantity,
                f"Donation from {donor_name} (received {donation_date.strftime('%b %d, %Y')})",
                payload.get("username"),
            )

    return JsonResponse({
        "success": True,
        "stored_in_inventory": stored,
        "stock": _stock_payload(stock),
        "donation": {
            "id": donation.id,
            "donor_name": donation.donor_name,
            "contact_num": donation.contact_num,
            "goods_type": donation.goods_type,
            "quantity": donation.quantity,
            "unit": donation.unit,
            "donation_date": donation.donation_date.strftime("%b %d, %Y"),
            "status": donation.status,
            "disaster_type": disaster_type.disaster_type_name if disaster_type else "",
        },
    })


@csrf_exempt
def cswd_add_relief_stock(request):
    """Lets CSWD staff record relief goods being put into storage —
    e.g. after a donation is sorted, or a fresh batch of sacks/packs
    arrives. Adds to the existing ReliefStock row for that goods_type
    rather than replacing it, so repeated restocks accumulate."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    goods_type = _inventory_item_name(payload.get("goods_type"))
    if not goods_type:
        return JsonResponse({"message": "Select an item that is in the inventory."}, status=400)

    quantity = _whole_quantity(payload.get("quantity"))
    if quantity is None:
        return JsonResponse({"message": "Quantity must be a positive whole number."}, status=400)

    with transaction.atomic():
        stock = _stock_for_goods(goods_type, create=False)
        stock.quantity += quantity
        stock.save()
        _log_movement(stock, "in", "restock", quantity, "Restocked by CSWD", payload.get("username"))

    return JsonResponse({"success": True, "stock": _stock_payload(stock)})


@csrf_exempt
def cswd_add_inventory_item(request):
    """POST {name, unit, good_for, quantity?}: CSWD adds a NEW item to the inventory
    (e.g. rice / kg, canned sardines / pcs, noodles / pcs, water bottle /
    pcs), optionally with a starting quantity."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    name = _clean_item_name(payload.get("name"))
    unit = _clean_unit(payload.get("unit"))
    good_for = _clean_good_for(payload.get("good_for"))
    if name.lower() == "rice":
        good_for = good_for or "rice pack"
    if not name or not unit:
        return JsonResponse({"success": False, "message": "Item name and unit are required."}, status=400)
    if not good_for:
        return JsonResponse({"success": False, "message": "Choose which pack this item is good for (rice, food, medicine or water pack)."}, status=400)
    if name.lower() in PACK_TYPES:
        return JsonResponse({"success": False, "message": "That name is reserved for a pack type."}, status=400)
    if name.lower() == "rice" and unit != "kg":
        return JsonResponse({"success": False, "message": "Rice is counted in kg only."}, status=400)
    if len(name) > 100:
        return JsonResponse({"success": False, "message": "Item name is too long (100 characters max)."}, status=400)

    quantity = _whole_quantity(payload.get("quantity") or 0, allow_zero=True)
    if quantity is None:
        return JsonResponse({"success": False, "message": "Starting quantity must be a non-negative whole number."}, status=400)

    with transaction.atomic():
        if ReliefStock.objects.filter(goods_type__iexact=name).exists():
            return JsonResponse({"success": False, "message": f"\"{name}\" is already in the inventory."}, status=409)
        stock = ReliefStock.objects.create(goods_type=name.lower(), unit=unit, quantity=quantity, category=good_for)
        _log_movement(stock, "in", "initial", quantity, "Starting quantity when the item was added", payload.get("username"))

    return JsonResponse({"success": True, "item": _stock_payload(stock)}, status=201)


@csrf_exempt
def cswd_set_item_good_for(request):
    """POST {item_id, good_for}: change which pack an inventory item is
    good for (rice / canned goods / food / medicine / water pack)."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    item = ReliefStock.objects.filter(id=payload.get("item_id") or 0).first()
    if not item:
        return JsonResponse({"success": False, "message": "That inventory item was not found."}, status=404)
    if item.goods_type.lower() in PACK_TYPES:
        return JsonResponse({"success": False, "message": "A pack itself has no \"good for\" setting."}, status=400)

    good_for = _clean_good_for(payload.get("good_for"))
    if not good_for:
        return JsonResponse({"success": False, "message": "Choose a pack."}, status=400)

    item.category = good_for
    item.save(update_fields=["category"])
    return JsonResponse({"success": True, "item": _stock_payload(item)})


@csrf_exempt
def cswd_pack_item_set(request):
    """POST {item_id, pack_type, quantity_per_pack}: put an inventory item
    into the recipe of a pack (rice / canned goods / food / medicine / water pack), or
    change how much of it goes into one pack. An item belongs to one pack
    at a time. POST {item_id, remove: true}: take it out of its pack."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    item = ReliefStock.objects.filter(id=payload.get("item_id") or 0).first()
    if not item:
        return JsonResponse({"success": False, "message": "That inventory item was not found."}, status=404)
    if item.goods_type.lower() in PACK_TYPES:
        return JsonResponse({"success": False, "message": "A pack can't be packed into another pack."}, status=400)

    if payload.get("remove"):
        PackComponent.objects.filter(item=item).delete()
        return JsonResponse({"success": True})

    pack_type = _clean_good_for(payload.get("pack_type"))
    if not pack_type:
        return JsonResponse({"success": False, "message": "Choose which pack this item goes into."}, status=400)

    existing = PackComponent.objects.filter(item=item).first()
    if existing and _component_pack_type(existing) != pack_type:
        return JsonResponse({
            "success": False,
            "message": f"{item.get_goods_type_display()} is already in the {_component_pack_type(existing)}. Remove it from there first.",
        }, status=400)

    per_pack = _whole_quantity(payload.get("quantity_per_pack"))
    if per_pack is None:
        return JsonResponse({"success": False, "message": "Quantity per pack must be a positive whole number."}, status=400)

    if item.goods_type.lower() == "rice" and per_pack > RICE_MAX_PER_PACK:
        return JsonResponse({"success": False, "message": f"A pack can hold at most {RICE_MAX_PER_PACK} kg of rice."}, status=400)

    PackComponent.objects.update_or_create(item=item, defaults={"quantity_per_pack": per_pack, "pack_type": pack_type})
    return JsonResponse({"success": True})


@csrf_exempt
def cswd_assemble_packs(request):
    """POST {pack_type, packs}: make N packs of one pack type (rice / food /
    medicine / water pack) from that pack type's recipe. Deducts
    quantity_per_pack x N of every recipe item of that type from storage
    and adds N to the pack type's stock, all or nothing — if any item is
    short, nothing changes and the message says which."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    pack_type = _clean_good_for(payload.get("pack_type"))
    if not pack_type:
        return JsonResponse({"success": False, "message": "Choose which pack to make: rice, food, medicine or water pack."}, status=400)

    packs = _whole_quantity(payload.get("packs"))
    if packs is None:
        return JsonResponse({"success": False, "message": "Number of packs must be a positive whole number."}, status=400)

    with transaction.atomic():
        components = [
            c for c in PackComponent.objects.select_for_update().select_related("item")
            if _component_pack_type(c) == pack_type
        ]
        if not components:
            return JsonResponse({"success": False, "message": f"Add at least one item to the {pack_type} first."}, status=400)

        locked = {
            s.id: s
            for s in ReliefStock.objects.select_for_update().filter(id__in=[c.item_id for c in components])
        }
        short = []
        for c in components:
            need = c.quantity_per_pack * packs
            have = locked[c.item_id].quantity
            if have < need:
                short.append(f"{c.item.get_goods_type_display()} (need {need} {c.item.unit}, have {have})")
        if short:
            return JsonResponse({
                "success": False,
                "message": f"Not enough in storage for {packs} {pack_type}(s): " + ", ".join(short) + ".",
            }, status=400)

        for c in components:
            stock = locked[c.item_id]
            stock.quantity -= c.quantity_per_pack * packs
            stock.save()
            _log_movement(stock, "out", "packed", c.quantity_per_pack * packs,
                          f"Used to make {packs} {pack_type}{'' if packs == 1 else 's'}", payload.get("username"))

        _ensure_builtin_stock()
        pack_stock = _stock_for_goods(pack_type, unit=DEFAULT_UNITS[pack_type])
        pack_stock.quantity += packs
        pack_stock.save()
        _log_movement(pack_stock, "in", "pack_made", packs,
                      f"Assembled from inventory items", payload.get("username"))

    return JsonResponse({"success": True, "packs": packs, "pack_stock": _stock_payload(pack_stock)})


@csrf_exempt
def cswd_manual_pack(request):
    """POST {pack_type, packs, items: [{item_id, quantity_per_pack}, ...]}:
    CSWD packs inventory items by hand into N packs of one pack type. Nothing is saved as a recipe: it
    deducts quantity_per_pack x N of each item from storage and adds N to
    that pack type's stock, all or nothing — if any item is short, nothing
    changes and the message says which."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    pack_type = _clean_good_for(payload.get("pack_type"))
    if not pack_type:
        return JsonResponse({"success": False, "message": "Choose a rice, food, medicine or water pack."}, status=400)

    packs = _whole_quantity(payload.get("packs"))
    if packs is None:
        return JsonResponse({"success": False, "message": "Number of packs must be a positive whole number."}, status=400)

    wanted = {}  # item id -> quantity per pack
    for row in payload.get("items") or []:
        try:
            item_id = int(row.get("item_id"))
            per_pack = _whole_quantity(row.get("quantity_per_pack"))
            if item_id <= 0 or per_pack is None:
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            return JsonResponse({"success": False, "message": "Every item needs a quantity of 1 or more."}, status=400)
        wanted[item_id] = wanted.get(item_id, 0) + per_pack
    if not wanted:
        return JsonResponse({"success": False, "message": "Add at least one item to pack."}, status=400)

    with transaction.atomic():
        _ensure_builtin_stock()
        locked = {s.id: s for s in ReliefStock.objects.select_for_update().filter(id__in=wanted.keys())}
        if len(locked) != len(wanted):
            return JsonResponse({"success": False, "message": "One of the items was not found in the inventory."}, status=404)

        short = []
        for item_id, per_pack in wanted.items():
            stock = locked[item_id]
            if stock.goods_type.lower() in PACK_TYPES:
                return JsonResponse({"success": False, "message": "A pack can't be packed into another pack."}, status=400)
            if stock.goods_type.lower() == "rice" and per_pack > RICE_MAX_PER_PACK:
                return JsonResponse({"success": False, "message": f"A pack can hold at most {RICE_MAX_PER_PACK} kg of rice."}, status=400)
            need = per_pack * packs
            if stock.quantity < need:
                short.append(f"{stock.get_goods_type_display()} (need {need} {stock.unit}, have {stock.quantity})")
        if short:
            return JsonResponse({
                "success": False,
                "message": f"Not enough in storage for {packs} {pack_type}(s): " + ", ".join(short) + ".",
            }, status=400)

        for item_id, per_pack in wanted.items():
            stock = locked[item_id]
            stock.quantity -= per_pack * packs
            stock.save()
            _log_movement(stock, "out", "packed", per_pack * packs,
                          f"Used to make {packs} {pack_type}{'' if packs == 1 else 's'}", payload.get("username"))

        pack_stock = _stock_for_goods(pack_type, unit=DEFAULT_UNITS[pack_type])
        pack_stock.quantity += packs
        pack_stock.save()
        _log_movement(pack_stock, "in", "pack_made", packs,
                      f"Assembled from inventory items", payload.get("username"))

    return JsonResponse({"success": True, "packs": packs, "pack_stock": _stock_payload(pack_stock)})


@csrf_exempt
def cswd_record_relief(request):
    """Logs a relief release to a BARANGAY (its evacuation center) — no
    longer to an individual household — and deducts the released quantity
    from ReliefStock for that goods_type. Fails with a 400 if there isn't
    enough of that goods type left in storage, so stock can never go
    negative. The number of households inside the evacuation center at
    the time is saved on the release (households_served)."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    barangay_obj = Barangay.objects.filter(
        barangay_name__iexact=(payload.get("barangay") or "").strip()
    ).first()
    barangay = barangay_obj.barangay_name if barangay_obj else ""
    goods_type = _clean_goods_name(payload.get("goods_type"))
    remarks = (payload.get("remarks") or "").strip()
    username = (payload.get("username") or "").strip()

    if not barangay_obj or not goods_type:
        return JsonResponse({"message": "Select a valid barangay and an assembled relief pack before releasing goods."}, status=400)
    if len(remarks) > 255:
        return JsonResponse({"message": "Remarks must be 255 characters or fewer."}, status=400)

    quantity = _whole_quantity(payload.get("quantity"))
    if quantity is None:
        return JsonResponse({"message": "Quantity must be a positive whole number."}, status=400)

    # Every release has an explicitly selected destination. For a barangay
    # with no registered evacuation center, the operator chooses the
    # Barangay-wide destination in the CSWD form.
    center = None
    center_id = str(payload.get("evacuation_center_id") or "").strip()
    barangay_centers = EvacuationCenter.objects.filter(barangay__iexact=barangay)
    if barangay_centers.exists():
        if not center_id.isdigit():
            return JsonResponse({"message": "Select the evacuation center that will receive the packs."}, status=400)
        center = barangay_centers.filter(id=int(center_id)).first()
        if center is None:
            return JsonResponse({"message": f"That evacuation center is not in {barangay}."}, status=400)
    elif center_id != "barangay-wide":
        return JsonResponse({"message": "Select Barangay-wide as the destination (no evacuation center is registered)."}, status=400)

    # How many households this release covers: those currently inside the
    # evacuation center, or all confirmed households of the barangay when
    # the barangay has no center set up.
    if center:
        households_served = _households_in_center(center)
    else:
        households_served = Household.objects.filter(
            registration_complete=True, status="confirmed", barangay__iexact=barangay
        ).count()

    # An explicit purpose is mandatory. "general" represents a real
    # operator selection, and maps to NULL in the existing disaster FK.
    disaster_type = None
    disaster_type_id = str(payload.get("disaster_type_id") or "").strip()
    if disaster_type_id != "general":
        if not disaster_type_id.isdigit():
            return JsonResponse({"message": "Select a release purpose or disaster type."}, status=400)
        disaster_type = DisasterType.objects.filter(id=int(disaster_type_id)).first()
        if disaster_type is None:
            return JsonResponse({"message": "Selected disaster type was not found."}, status=400)

    try:
        with transaction.atomic():
            stock = _stock_for_goods(goods_type, create=False)
            if not stock or stock.quantity < quantity:
                left = stock.quantity if stock else 0
                return JsonResponse({
                    "message": f"Not enough assembled {goods_type} in Inventory (only {left} packs left).",
                }, status=400)

            # A conditional update prevents two overlapping requests from
            # spending the same finished packs, even if row-level locks are
            # unavailable on the configured database backend.
            changed = ReliefStock.objects.filter(
                pk=stock.pk, quantity__gte=quantity
            ).update(quantity=F("quantity") - quantity)
            if changed != 1:
                return JsonResponse({
                    "message": f"{goods_type} stock changed while releasing. Refresh Inventory and try again.",
                }, status=409)
            stock.refresh_from_db(fields=["quantity"])

            relief = ReliefDistribution.objects.create(
                household=None,
                barangay=barangay_obj,
                evacuation_center=center,
                households_served=households_served,
                disaster_type=disaster_type,
                goods_type=stock.goods_type,
                quantity_given=quantity,
                distributed_by=username,
                remarks=remarks,
            )
            _log_movement(
                stock, "out", "released", quantity,
                f"Released to {barangay}" + (f" — {center.name}" if center else "") + f" (Tracking {relief.tracking_number})",
                username,
            )
    except Exception as exc:
        return JsonResponse({"message": f"Could not record this relief release: {exc}"}, status=400)

    return JsonResponse({
        "success": True,
        "relief": {
            "barangay": barangay,
            "evacuation_center": center.name if center else "",
            "households_served": households_served,
            "goods_type": relief.get_goods_type_display(),
            "quantity": relief.quantity_given,
            "tracking_number": relief.tracking_number,
            "id": relief.id,
            "claim_status": relief.claim_status,
            "claim_status_label": relief.get_claim_status_display(),
            "distributed_at": _format_ph(relief.distribution_date, "%b %d, %Y"),
        },
        "stock": {"goods_type": stock.goods_type, "label": stock.get_goods_type_display(), "quantity": stock.quantity},
    })


def _barangay_legacy_canned_balance(barangay_obj):
    """Remaining OLD canned-only packs that arrived at this barangay.

    This is informational only. Never add these to the Food Pack total,
    because the physical goods in an older canned-only pack may differ.
    """
    if barangay_obj is None:
        return 0
    received = (ReliefDistribution.objects.filter(
        barangay=barangay_obj, household__isnull=True,
        claim_status="claimed", goods_type__iexact="canned goods pack"
    ).aggregate(total=Sum("quantity_given"))["total"] or 0)
    distributed = (ReliefDistribution.objects.filter(
        barangay=barangay_obj, household__isnull=False,
        goods_type__iexact="canned goods pack"
    ).exclude(claim_status="cancelled").aggregate(total=Sum("quantity_given"))["total"] or 0)
    return max(0, received - distributed)


def _barangay_relief_pool(barangay_obj):
    """Relief goods a barangay can still give to households, per goods
    type: everything CSWD released to it that has been marked Received,
    minus what it already handed out to households (cancelled ignored)."""

    # Only the four actively assembled pack types can be distributed. Keep
    # the old canned-pack ledger entries untouched, but do not count them as
    # Food Packs: older canned-only packs were not assembled with the same
    # ingredients as current Food Packs.
    pool = {g: 0 for g in CURRENT_PACK_TYPES}
    received = (
        ReliefDistribution.objects
        .filter(barangay=barangay_obj, household__isnull=True, claim_status="claimed")
        .values("goods_type").annotate(q=Sum("quantity_given"))
    )
    given = (
        ReliefDistribution.objects
        .filter(barangay=barangay_obj, household__isnull=False)
        .exclude(claim_status="cancelled")
        .values("goods_type").annotate(q=Sum("quantity_given"))
    )
    for row in received:
        key = (row["goods_type"] or "").lower()
        if key in pool:
            pool[key] += row["q"] or 0
    for row in given:
        key = (row["goods_type"] or "").lower()
        if key in pool:
            pool[key] -= row["q"] or 0
    return {k: max(v, 0) for k, v in pool.items()}


@csrf_exempt
def barangay_record_relief(request):
    """Barangay Staff give relief goods to a household that is currently
    checked in at one of THEIR barangay's evacuation centers. The goods
    come out of the barangay's own pool (what CSWD released to the
    barangay and was marked Received), not directly out of CSWD storage,
    so it fails with a 400 when the barangay doesn't have enough left."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    username = (payload.get("username") or "").strip()
    valid_barangay = _barangay_for_username(username)
    if not valid_barangay:
        return JsonResponse({
            "message": "Couldn't determine this account's barangay. "
                       "Set its First Name in Django admin > Users to its barangay.",
        }, status=403)
    barangay_obj = Barangay.objects.filter(barangay_name__iexact=valid_barangay).first()

    household_code = (payload.get("household_code") or "").strip()
    goods_type = _clean_goods_name(payload.get("goods_type"))
    remarks = (payload.get("remarks") or "").strip()

    if not household_code or not goods_type:
        return JsonResponse({"message": "Select a household and a rice, food, medicine, or water pack."}, status=400)
    if len(remarks) > 255:
        return JsonResponse({"message": "Remarks must be 255 characters or fewer."}, status=400)

    quantity = _whole_quantity(payload.get("quantity"))
    if quantity is None:
        return JsonResponse({"message": "Quantity must be a positive whole number."}, status=400)

    household = Household.objects.filter(household_code=household_code).first()
    if (not household or not household.registration_complete
            or household.barangay.strip().lower() != valid_barangay.lower()
            or household.status != "confirmed"):
        return JsonResponse({"message": "Select a confirmed household registered in your barangay."}, status=400)

    # The household must currently be checked in at this barangay's center.
    attendance = (
        Attendance.objects
        .filter(household=household, attendance_status="Present",
                evacuation_center__barangay__iexact=valid_barangay)
        .select_related("evacuation_center")
        .order_by("-check_in_time")
        .first()
    )
    if not attendance:
        return JsonResponse({
            "message": f"{household.full_name}'s household is not checked in at an evacuation center in {valid_barangay}.",
        }, status=400)

    # The operator must deliberately select General Relief or a disaster.
    # General maps to the existing nullable FK; no schema change is needed.
    disaster_type = None
    disaster_type_id = str(payload.get("disaster_type_id") or "").strip()
    if disaster_type_id != "general":
        if not disaster_type_id.isdigit():
            return JsonResponse({"message": "Select General Relief or a disaster type."}, status=400)
        disaster_type = DisasterType.objects.filter(id=int(disaster_type_id), status="active").first()
        if disaster_type is None:
            return JsonResponse({"message": "Selected active disaster type was not found."}, status=400)

    with transaction.atomic():
        # Lock this barangay's batches so two staff can't both spend the
        # same remaining goods.
        list(ReliefDistribution.objects.select_for_update().filter(barangay=barangay_obj, household__isnull=True))
        pool = _barangay_relief_pool(barangay_obj)
        left = pool.get(goods_type, 0)
        if left < quantity:
            return JsonResponse({
                "message": f"Not enough {goods_type} left for your barangay (only {left} received and available).",
            }, status=400)

        relief = ReliefDistribution.objects.create(
            household=household,
            barangay=barangay_obj,
            evacuation_center=attendance.evacuation_center,
            households_served=1,
            disaster_type=disaster_type,
            goods_type=goods_type,
            quantity_given=quantity,
            distributed_by=username,
            remarks=remarks,
        )
        pool = _barangay_relief_pool(barangay_obj)

    return JsonResponse({
        "success": True,
        "relief": {
            "id": relief.id,
            "household_code": household.household_code,
            "family_name": household.full_name.split(" ")[-1] if household.full_name else household.household_code,
            "evacuation_center": attendance.evacuation_center.name,
            "goods_type": relief.get_goods_type_display(),
            "quantity": relief.quantity_given,
            "tracking_number": relief.tracking_number,
            "claim_status": relief.claim_status,
            "status": relief.get_claim_status_display(),
            "date": _format_ph(relief.distribution_date, "%b %d, %Y"),
        },
        "relief_pool": pool,
    })


@csrf_exempt
def barangay_update_relief_status(request):
    """Barangay Staff update relief releases of THEIR barangay.
    - A batch CSWD released to the barangay can only be confirmed as
      Received (claimed) — this is the barangay confirming the goods
      arrived. CSWD has no status actions; it just sees the result.
    - A release the barangay gave to a household moves through
      Processing -> Ready for Pickup -> Received.
    Scoped to the staff account's barangay (First Name in Django admin).
    Once Received, a release is locked."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    new_status = (payload.get("status") or "").strip()
    username = (payload.get("username") or "").strip()

    if new_status not in ("processing", "ready", "claimed"):
        return JsonResponse({"message": "Status must be processing, ready or claimed."}, status=400)

    valid_barangay = _barangay_for_username(username)
    if not valid_barangay:
        return JsonResponse({
            "message": "Couldn't determine this account's barangay. "
                       "Set its First Name in Django admin > Users to its barangay.",
        }, status=403)

    try:
        relief_id = int(payload.get("id"))
    except (TypeError, ValueError):
        return JsonResponse({"message": "A valid relief release id is required."}, status=400)

    with transaction.atomic():
        relief = (
            ReliefDistribution.objects.select_for_update()
            .select_related("barangay")
            .filter(id=relief_id, barangay__barangay_name__iexact=valid_barangay)
            .first()
        )
        if not relief:
            return JsonResponse({"message": "Relief release not found for your barangay."}, status=404)

        if relief.claim_status == "claimed":
            return JsonResponse({"message": "This relief was already received, so it can no longer be edited."}, status=400)

        if relief.claim_status == "cancelled":
            return JsonResponse({"message": "This release was cancelled and can't be changed."}, status=400)

        if relief.household_id is None and new_status != "claimed":
            return JsonResponse({
                "message": "Goods released to your barangay can only be confirmed as Received.",
            }, status=400)

        if new_status == relief.claim_status:
            return JsonResponse({"message": "Release is already in that status."}, status=400)

        # A household distribution must be prepared before it is marked
        # received; a CSWD -> Barangay batch is received directly when it arrives.
        if relief.household_id is not None:
            current = "processing" if relief.claim_status == "pending" else relief.claim_status
            expected = {"processing": "ready", "ready": "claimed"}.get(current)
            if new_status != expected:
                return JsonResponse({
                    "message": "Complete the relief steps in order: Processing, Ready for Pickup, then Received.",
                }, status=400)

        relief.claim_status = new_status
        relief.status_updated_by = username
        if new_status == "claimed":
            relief.claimed_at = timezone.now()
        relief.save()

    return JsonResponse({
        "success": True,
        "relief": {
            "id": relief.id,
            "claim_status": relief.claim_status,
            "status": relief.get_claim_status_display(),
            "claimed_at": _format_ph(relief.claimed_at, "%b %d, %Y %I:%M %p"),
        },
    })


@csrf_exempt
def drrm_dashboard(request):
    """City-wide DRRM Officer view — every barangay's registration
    pipeline at a glance, plus the fully-confirmed household roster used
    for evacuation/relief planning. DRRM Officers aren't scoped to a
    single barangay the way Purok Presidents / Barangay Staff are."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    all_qs = Household.objects.filter(registration_complete=True)
    confirmed_qs = (
        all_qs.filter(status="confirmed")
        .prefetch_related("family_members")
        .order_by("-created_at")
    )

    barangay_breakdown = [
        {
            "barangay": row["barangay"] or "Unspecified",
            "households": row["total"],
        }
        for row in confirmed_qs.values("barangay").annotate(total=Count("id")).order_by("-total")
    ]

    data = {
        "total_households": confirmed_qs.count(),
        "pending_review": all_qs.filter(status="pending").count(),
        "awaiting_barangay_confirmation": all_qs.filter(status="approved").count(),
        "rejected": all_qs.filter(status="rejected").count(),
        "priority_beneficiaries": _priority_beneficiary_counts(confirmed_qs),
        "barangay_breakdown": barangay_breakdown,
        "households": _serialize_households(confirmed_qs),
    }

    return JsonResponse(data)


def _serialize_route(r):
    return {
        "id": r.id,
        "evacuation_center_id": r.evacuation_center_id,
        "evacuation_center_name": r.evacuation_center.name,
        "barangay": r.evacuation_center.barangay,
        "start_location": r.start_location,
        "route_distance": r.route_distance,
        "estimated_time": r.estimated_time,
        "road_condition": r.road_condition,
        "route_status": r.route_status,
        "pinned_at": _format_ph(r.created_at, "%b %d, %Y %I:%M %p"),
    }


@csrf_exempt
def drrm_routes(request):
    """GET: evacuation centers (for the 'pin a route' form's dropdown)
    plus every existing route, city-wide — DRRM Officers aren't scoped
    to one barangay (see drrm_dashboard above).
    POST: pin a new route to a center."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method == "POST":
        try:
            payload = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"message": "Invalid JSON body."}, status=400)

        center_id = payload.get("evacuation_center_id")
        start_location = (payload.get("start_location") or "").strip()
        route_distance = (payload.get("route_distance") or "").strip()
        estimated_time = (payload.get("estimated_time") or "").strip()
        road_condition = (payload.get("road_condition") or "clear").strip()
        route_status = (payload.get("route_status") or "active").strip()

        if not center_id or not start_location:
            return JsonResponse(
                {"message": "Evacuation center and start location are required."}, status=400
            )

        try:
            center = EvacuationCenter.objects.get(id=center_id)
        except EvacuationCenter.DoesNotExist:
            return JsonResponse({"message": "Evacuation center not found."}, status=404)

        valid_conditions = dict(EvacuationRoute.ROAD_CONDITION_CHOICES)
        if road_condition not in valid_conditions:
            return JsonResponse(
                {"message": f"road_condition must be one of: {', '.join(valid_conditions)}."}, status=400
            )

        valid_statuses = dict(EvacuationRoute.ROUTE_STATUS_CHOICES)
        if route_status not in valid_statuses:
            return JsonResponse(
                {"message": f"route_status must be one of: {', '.join(valid_statuses)}."}, status=400
            )

        route = EvacuationRoute.objects.create(
            evacuation_center=center,
            start_location=start_location,
            route_distance=route_distance,
            estimated_time=estimated_time,
            road_condition=road_condition,
            route_status=route_status,
        )

        return JsonResponse({"success": True, "route": _serialize_route(route)}, status=201)

    if request.method != "GET":
        return JsonResponse({"message": "GET or POST required."}, status=405)

    centers = [
        {"id": c.id, "name": c.name, "barangay": c.barangay}
        for c in EvacuationCenter.objects.all().order_by("barangay", "name")
    ]
    routes = [
        _serialize_route(r)
        for r in EvacuationRoute.objects.select_related("evacuation_center").all()
    ]

    return JsonResponse({"centers": centers, "routes": routes})


def _serialize_disaster_type(dt):
    """One disaster situation. Dates are ISO (YYYY-MM-DD) so the edit form's
    <input type="date"> can use them directly. `donations` / `attendance`
    count the records tied to it (they decide whether it can be deleted)."""
    return {
        "id": dt.id,
        "name": dt.disaster_type_name,
        "status": dt.status,
        "start_date": dt.start_date.isoformat() if dt.start_date else "",
        "end_date": dt.end_date.isoformat() if dt.end_date else "",
        "donations": dt.donations.count(),
        "attendance": dt.attendance_records.count(),
    }


@csrf_exempt
def drrm_disaster_types(request):
    """GET: barangays + disaster types (dropdown data for the DRRM
    Disaster Situation and Routes tabs)."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "GET":
        return JsonResponse({"message": "GET required."}, status=405)

    from .models import DisasterType

    return JsonResponse({
        "barangays": list(Barangay.objects.order_by("barangay_name").values_list("barangay_name", flat=True)),
        "disaster_types": [
            _serialize_disaster_type(dt)
            for dt in DisasterType.objects.order_by("-start_date", "disaster_type_name")
        ],
    })


@csrf_exempt
def drrm_add_disaster_type(request):
    """POST: add a new disaster situation (DisasterType row) from the
    'Disaster Situations' sub-panel of the Disaster Location Info tab.
    Matches Process 3.2 (Disaster Situation) in the thesis DFD."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    from .models import DisasterType

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    name = (payload.get("disaster_type_name") or "").strip()
    if not name:
        return JsonResponse({"message": "Disaster name is required."}, status=400)

    status = (payload.get("status") or "active").strip()
    valid_statuses = dict(DisasterType.STATUS_CHOICES)
    if status not in valid_statuses:
        return JsonResponse({"message": f"Status must be one of: {', '.join(valid_statuses)}."}, status=400)

    start_date_raw = payload.get("start_date")
    end_date_raw = payload.get("end_date")
    start_date = parse_date(start_date_raw) if start_date_raw else None
    end_date = parse_date(end_date_raw) if end_date_raw else None

    dt = DisasterType.objects.create(
        disaster_type_name=name,
        start_date=start_date,
        end_date=end_date,
        status=status,
    )
    return JsonResponse({"success": True, "disaster_type": _serialize_disaster_type(dt)}, status=201)


@csrf_exempt
def drrm_update_disaster_type(request):
    """POST {id, disaster_type_name?, start_date?, end_date?, status?}:
    DRRM edits a disaster situation. Send only the fields that changed; an
    empty date string clears that date."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    from .models import DisasterType

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "message": "Invalid JSON body."}, status=400)

    try:
        dt = DisasterType.objects.get(id=payload.get("id"))
    except (DisasterType.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "message": "Disaster situation not found."}, status=404)

    if "disaster_type_name" in payload:
        name = (payload.get("disaster_type_name") or "").strip()
        if not name:
            return JsonResponse({"success": False, "message": "Disaster name is required."}, status=400)
        if len(name) > 100:
            return JsonResponse({"success": False, "message": "Disaster name must be 100 characters or fewer."}, status=400)
        dt.disaster_type_name = name

    if "status" in payload:
        status = (payload.get("status") or "").strip()
        valid = dict(DisasterType.STATUS_CHOICES)
        if status not in valid:
            return JsonResponse(
                {"success": False, "message": f"Status must be one of: {', '.join(valid)}."}, status=400
            )
        dt.status = status

    for field, label in (("start_date", "Start date"), ("end_date", "End date")):
        if field in payload:
            raw = payload.get(field)
            if not raw:
                setattr(dt, field, None)
                continue
            try:
                parsed = parse_date(str(raw))
            except ValueError:
                parsed = None
            if parsed is None:
                return JsonResponse({"success": False, "message": f"{label} must be a valid date (YYYY-MM-DD)."}, status=400)
            setattr(dt, field, parsed)

    if dt.start_date and dt.end_date and dt.end_date < dt.start_date:
        return JsonResponse({"success": False, "message": "End date can't be before the start date."}, status=400)

    dt.save()
    return JsonResponse({"success": True, "disaster_type": _serialize_disaster_type(dt)})


@csrf_exempt
def drrm_delete_disaster_type(request):
    """POST {id}: DRRM removes a disaster situation.

    Donations and evacuee attendance records point at disaster situations
    (and would silently lose their label if it were deleted), so a situation
    that already has records is refused -- set it to 'closed' instead."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    from .models import DisasterType

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "message": "Invalid JSON body."}, status=400)

    try:
        dt = DisasterType.objects.get(id=payload.get("id"))
    except (DisasterType.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "message": "Disaster situation not found."}, status=404)

    donations, attendance = dt.donations.count(), dt.attendance_records.count()
    if donations or attendance:
        parts = []
        if donations:
            parts.append(f"{donations} donation{'s' if donations != 1 else ''}")
        if attendance:
            parts.append(f"{attendance} attendance record{'s' if attendance != 1 else ''}")
        return JsonResponse(
            {
                "success": False,
                "message": (
                    f"\"{dt.disaster_type_name}\" is linked to {' and '.join(parts)} and can't be deleted. "
                    "Set its status to closed instead."
                ),
            },
            status=409,
        )

    try:
        dt.delete()
    except (ProtectedError, RestrictedError):
        return JsonResponse(
            {"success": False, "message": "This disaster situation is still referenced by other records and can't be deleted."},
            status=409,
        )

    return JsonResponse({"success": True})


@csrf_exempt
def drrm_update_route(request):
    """POST {id, route_status?, road_condition?}: DRRM edits a pinned
    route. route_status is also the route's risk level (safe / low /
    medium / high / critical), which drives the shaded risk areas on the
    map. Send either field or both."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    try:
        route = EvacuationRoute.objects.select_related("evacuation_center").get(id=payload.get("id"))
    except (EvacuationRoute.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "message": "Route not found."}, status=404)

    if "route_status" not in payload and "road_condition" not in payload:
        return JsonResponse(
            {"success": False, "message": "Provide route_status and/or road_condition."}, status=400
        )

    if "route_status" in payload:
        route_status = (payload.get("route_status") or "").strip()
        valid = dict(EvacuationRoute.ROUTE_STATUS_CHOICES)
        if route_status not in valid:
            return JsonResponse(
                {"success": False, "message": f"route_status must be one of: {', '.join(valid)}."},
                status=400,
            )
        route.route_status = route_status

    if "road_condition" in payload:
        road_condition = (payload.get("road_condition") or "").strip()
        valid = dict(EvacuationRoute.ROAD_CONDITION_CHOICES)
        if road_condition not in valid:
            return JsonResponse(
                {"success": False, "message": f"road_condition must be one of: {', '.join(valid)}."},
                status=400,
            )
        route.road_condition = road_condition

    route.save()
    return JsonResponse({"success": True, "route": _serialize_route(route)})


# ---------------------------------------------------------------------------
# DRRM Evacuation Map — evacuation centers and route risk levels
# ---------------------------------------------------------------------------

RISK_ORDER = {"safe": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}


def _center_eligibility(center):
    """(usable, reason) — a closed or full center is shown on the map but
    is never *recommended* as the destination."""
    if center.status != "open":
        return False, "Center is closed"
    if center.capacity and center.current_occupancy >= center.capacity:
        return False, "Center is full"
    return True, ""


def _highest_risk_by_barangay():
    """{barangay name (lowercase): 'low'|'medium'|'high'|'critical'}, taken
    from pinned routes' route_status. A route counts toward the barangay
    named in its start_location; 'safe' and the non-risk statuses (active,
    under_review, blocked) never register as a risk."""
    names = {n.strip().lower() for n in Barangay.objects.values_list("barangay_name", flat=True)}
    result = {}
    for start, status in EvacuationRoute.objects.values_list("start_location", "route_status"):
        key = (start or "").strip().lower()
        if key not in names:
            continue
        if RISK_ORDER.get(status, 0) > RISK_ORDER.get(result.get(key, ""), 0):
            result[key] = status
    return result


def _load_route_nodes():
    """Loads every evacuation center as a map node.

    Returns (node_info, center_objs): node_info maps node -> {"name", "lat",
    "lng", "type"} and center_objs maps node -> EvacuationCenter, where a
    center's node id is "c<id>". A center without its own coordinates uses
    its barangay's centroid.
    """
    barangays = {b.barangay_name.strip().lower(): b for b in Barangay.objects.all()}
    node_info = {}
    center_objs = {}
    for center in EvacuationCenter.objects.all():
        c_node = f"c{center.id}"
        home = barangays.get((center.barangay or "").strip().lower())
        lat = center.latitude if center.latitude is not None else (home.latitude if home else None)
        lng = center.longitude if center.longitude is not None else (home.longitude if home else None)
        node_info[c_node] = {"name": center.name, "lat": lat, "lng": lng, "type": "center"}
        center_objs[c_node] = center
    return node_info, center_objs


def _route_result_json(result, node_info, center_objs):
    """Turns a routing.find_nearest_centers_haversine() entry into API JSON."""
    center = center_objs[result["center"]]
    usable, reason = _center_eligibility(center)
    nodes, edges = result["nodes"], result["edges"]
    return {
        "center": {
            "id": center.id,
            "name": center.name,
            "barangay": center.barangay,
            "latitude": node_info[result["center"]]["lat"],
            "longitude": node_info[result["center"]]["lng"],
            "occupancy": center.current_occupancy,
            "capacity": center.capacity,
            "status": center.status,
        },
        "eligible": usable,
        "ineligible_reason": reason,
        "distance_km": result["distance_km"],
        "est_minutes": result["minutes"],
        "cost": result["cost"],
        "geometry": [
            [node_info[n]["lat"], node_info[n]["lng"]] for n in nodes
            if node_info[n]["lat"] is not None and node_info[n]["lng"] is not None
        ],
        "legs": [
            {
                "from": node_info[nodes[i]]["name"],
                "to": node_info[nodes[i + 1]]["name"],
                "distance_km": round(e["distance_km"], 2),
                "road_condition": e["condition"],
                "route_id": e["segment_id"],
            }
            for i, e in enumerate(edges)
        ],
    }


HAVERSINE_BLOCKED_CONDITIONS = ("impassable", "flooded")


def _route_is_blocked(route):
    """A pinned route is unusable if its road is flooded/impassable OR DRRM
    set its status to "Blocked" (route_status is a separate field)."""
    return route.road_condition in HAVERSINE_BLOCKED_CONDITIONS or route.route_status == "blocked"


# Same size as the red circle the map draws around a flagged barangay.
BLOCKED_AREA_RADIUS_KM = 0.7


def _blocked_center_nodes(node_info, from_barangay=None):
    """Center nodes (e.g. "c3") the Haversine search should skip because the
    road DRRM pinned to them is impassable or flooded.

    A center is skipped only when it HAS pinned routes and every one that
    applies is blocked. If `from_barangay` is given and that barangay has
    its own pinned route to the center, only that route counts; otherwise
    all routes to the center are considered. A center with no pinned route
    is never skipped (DRRM hasn't said anything about its road)."""
    start = (from_barangay or "").strip().lower()
    by_center = {}
    for route in EvacuationRoute.objects.all():
        by_center.setdefault(route.evacuation_center_id, []).append(route)

    blocked = set()
    for center_id, routes in by_center.items():
        relevant = [r for r in routes if start and (r.start_location or "").strip().lower() == start] or routes
        if all(_route_is_blocked(r) for r in relevant):
            blocked.add(f"c{center_id}")

    # Area rule: DRRM flags a whole barangay (the red circle on the map) by
    # setting its routes to flooded / impassable / blocked. A center that sits
    # inside that circle is skipped too, even if the route pinned to it
    # starts from a different barangay.
    by_name = {
        (b.barangay_name or "").strip().lower(): b
        for b in Barangay.objects.all()
        if b.latitude is not None and b.longitude is not None
    }
    flagged = {
        (r.start_location or "").strip().lower()
        for r in EvacuationRoute.objects.all() if _route_is_blocked(r)
    }
    for key in flagged:
        home = by_name.get(key)
        if not home:
            continue
        for node, info in node_info.items():
            if info.get("type") != "center" or info.get("lat") is None or info.get("lng") is None:
                continue
            if routing.haversine_km(home.latitude, home.longitude, info["lat"], info["lng"]) <= BLOCKED_AREA_RADIUS_KM:
                blocked.add(node)
    return blocked


def _nearest_route_from_point(lat, lng, center_id=None):
    """Nearest evacuation center (Haversine, straight-line distance) from an
    arbitrary lat/lng -- a resident's GPS fix, or their household's saved
    location. Centers whose road is flooded / impassable / blocked, or that
    sit inside a flagged barangay area, are skipped (_blocked_center_nodes).

    Returns (recommended, alternatives, message) -- recommended/alternatives
    are _route_result_json() dicts (or None/[] if nothing is available).
    """
    node_info, center_objs = _load_route_nodes()
    if not center_objs:
        return None, [], "No evacuation centers have been registered yet."

    source = "resident_start"
    node_info[source] = {"name": "Your location", "lat": lat, "lng": lng, "type": "start"}
    targets = list(center_objs.keys())
    if center_id:
        targets = [n for n in targets if str(center_objs[n].id) == str(center_id)]
        if not targets:
            return None, [], "That evacuation center can't be routed to."

    # Use the routes pinned from the barangay nearest to the resident, so a
    # blocked road from THEIR area counts even if another barangay's road to
    # the same center is still clear.
    nearest_brgy = min(
        (b for b in Barangay.objects.all() if b.latitude is not None and b.longitude is not None),
        key=lambda b: routing.haversine_km(lat, lng, b.latitude, b.longitude),
        default=None,
    )
    blocked = _blocked_center_nodes(node_info, nearest_brgy.barangay_name if nearest_brgy else None)
    open_targets = [n for n in targets if n not in blocked]
    results = routing.find_nearest_centers_haversine(
        lat, lng,
        [(n, node_info[n]["lat"], node_info[n]["lng"]) for n in open_targets],
        start_node=source,
    )
    if not results:
        if targets and not open_targets:
            if center_id:
                return None, [], "The road to this evacuation center is currently blocked, flooded or impassable. Follow official advisories from Barangay or DRRM."
            return None, [], "The roads to every evacuation center are currently blocked, flooded or impassable. Follow official advisories from Barangay or DRRM."
        return None, [], "No evacuation center has map coordinates yet, so the nearest one can't be found."

    routes = [_route_result_json(r, node_info, center_objs) for r in results]
    recommended = next((r for r in routes if r["eligible"]), None)
    alternatives = [r for r in routes if r is not recommended][:4]
    message = "" if recommended else "Centers were found, but none are currently open with space available."
    return recommended, alternatives, message


def _household_location(household):
    """Best known point for a household: their saved GPS fix if they gave
    one at registration, else their barangay's centroid. Returns
    (lat, lng, source) or (None, None, None) if neither is available."""
    if household.gps_lat is not None and household.gps_lng is not None:
        return household.gps_lat, household.gps_lng, "household_gps"

    name = (household.barangay or "").strip().lower()
    if name:
        barangay = Barangay.objects.filter(barangay_name__iexact=name).first()
        if barangay and barangay.latitude is not None and barangay.longitude is not None:
            return barangay.latitude, barangay.longitude, "barangay_centroid"

    return None, None, None


@csrf_exempt
def resident_nearest_route(request):
    """GET: for the resident app's evacuation map — the nearest open
    evacuation center with space from the resident's current position,
    ranked by straight-line (Haversine) distance. Centers behind a flooded
    / impassable / blocked road are skipped.

    Query params:
      mobile_number  required -- identifies the resident (used to fall
                     back to their saved household location, and so a
                     future version can log/personalize this per-account)
      lat, lng       optional -- resident's live GPS fix (e.g. from the
                     map screen's "show my location"). When omitted, falls
                     back to the household's saved gps_lat/gps_lng, then
                     to their barangay's centroid.
      center_id      optional -- force this evacuation center instead of
                     automatically picking the nearest eligible one
    """
    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "GET":
        return JsonResponse({"message": "GET required."}, status=405)

    mobile_number = (request.GET.get("mobile_number") or "").strip()
    if not mobile_number:
        return JsonResponse({"message": "Provide mobile_number."}, status=400)

    try:
        household = Household.objects.get(mobile_number=mobile_number)
    except Household.DoesNotExist:
        return JsonResponse({"message": "Household not found."}, status=404)

    lat_param, lng_param = request.GET.get("lat"), request.GET.get("lng")
    location_source = "live_gps"
    if lat_param is not None and lng_param is not None:
        try:
            lat, lng = float(lat_param), float(lng_param)
        except ValueError:
            return JsonResponse({"message": "lat/lng must be numbers."}, status=400)
    else:
        lat, lng, location_source = _household_location(household)
        if lat is None:
            return JsonResponse({
                "message": "We don't know your location yet. Enable location on the map, "
                           "or add your address during registration.",
            }, status=404)

    center_id = request.GET.get("center_id")

    recommended, alternatives, message = _nearest_route_from_point(lat, lng, center_id=center_id)

    return JsonResponse({
        "algorithm": "haversine",
        "avoid_risk": False,
        "start": {"latitude": lat, "longitude": lng, "source": location_source},
        "recommended": recommended,
        "alternatives": alternatives,
        "message": message,
    }, status=200 if recommended else 404)


@csrf_exempt
def drrm_fastest_route(request):
    """GET: nearest evacuation center from a barangay, ranked by straight-line
    (Haversine) distance from the barangay's coordinates. Centers behind a
    flooded / impassable / blocked road are skipped.

    Query params:
      from_barangay   required -- name of the starting barangay
      center_id       optional -- force this evacuation center instead of
                       automatically picking the nearest open one
    """

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "GET":
        return JsonResponse({"message": "GET required."}, status=405)

    from_name = (request.GET.get("from_barangay") or "").strip()
    if not from_name:
        return JsonResponse({"message": "Provide from_barangay."}, status=400)

    node_info, center_objs = _load_route_nodes()
    if not center_objs:
        return JsonResponse({
            "message": "No evacuation centers have been registered yet.",
        }, status=404)

    home = Barangay.objects.filter(barangay_name__iexact=from_name).first()
    if home is None or home.latitude is None or home.longitude is None:
        return JsonResponse({
            "message": f"'{from_name}' has no map coordinates yet, so the nearest center can't be found.",
        }, status=404)
    source = f"b{home.id}"
    node_info[source] = {"name": home.barangay_name, "lat": home.latitude, "lng": home.longitude, "type": "barangay"}
    start = {"name": home.barangay_name, "latitude": home.latitude, "longitude": home.longitude}

    targets = list(center_objs.keys())
    forced = request.GET.get("center_id")
    if forced:
        targets = [n for n in targets if str(center_objs[n].id) == str(forced)]
        if not targets:
            return JsonResponse({"message": "That evacuation center can't be routed to."}, status=404)

    blocked = _blocked_center_nodes(node_info, home.barangay_name)
    open_targets = [n for n in targets if n not in blocked]
    results = routing.find_nearest_centers_haversine(
        home.latitude, home.longitude,
        [(n, node_info[n]["lat"], node_info[n]["lng"]) for n in open_targets],
        start_node=source,
    )
    if not results:
        all_blocked = bool(targets) and not open_targets
        return JsonResponse({
            "message": (f"The roads to every evacuation center from '{from_name}' are flooded or impassable."
                        if all_blocked else f"No evacuation center could be found from '{from_name}'."),
        }, status=404)

    routes = [_route_result_json(r, node_info, center_objs) for r in results]
    recommended = next((r for r in routes if r["eligible"]), None)
    alternatives = [r for r in routes if r is not recommended][:4]

    return JsonResponse({
        "algorithm": "haversine",
        "avoid_risk": False,
        "start": start,
        "recommended": recommended,
        "alternatives": alternatives,
        "message": "" if recommended else "Centers were found, but none are currently open with space available.",
    })


@csrf_exempt
def drrm_delete_evacuation_center(request):
    """POST {id}: DRRM removes an evacuation center from the map.

    Saved routes pointing at the center are deleted with it (a route to a
    center that no longer exists is meaningless). If evacuees have already
    been checked in there, the delete is refused so attendance history isn't
    wiped -- set the center to 'closed' instead."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    try:
        center = EvacuationCenter.objects.get(id=payload.get("id"))
    except (EvacuationCenter.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "message": "Evacuation center not found."}, status=404)

    if Attendance.objects.filter(evacuation_center=center).exists():
        return JsonResponse(
            {
                "success": False,
                "message": (
                    f"\"{center.name}\" has evacuee attendance records and can't be deleted. "
                    "Set its status to closed instead."
                ),
            },
            status=409,
        )

    try:
        with transaction.atomic():
            EvacuationRoute.objects.filter(evacuation_center=center).delete()
            center.delete()
    except (ProtectedError, RestrictedError):
        return JsonResponse(
            {"success": False, "message": "This center is still referenced by other records and can't be deleted."},
            status=409,
        )

    return JsonResponse({"success": True})


@csrf_exempt
def drrm_map(request):
    """GET: everything the DRRM evacuation map draws — barangays, evacuation
    centers and route risk levels — plus a list of what's still missing
    coordinates so the UI can tell the officer what to fill in."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "GET":
        return JsonResponse({"message": "GET required."}, status=405)

    risk_levels = _highest_risk_by_barangay()
    household_counts = {
        (row["barangay"] or "").strip().lower(): row["total"]
        for row in Household.objects.filter(registration_complete=True, status="confirmed")
        .values("barangay").annotate(total=Count("id"))
    }

    all_barangays = list(Barangay.objects.order_by("barangay_name"))
    located = [b for b in all_barangays if None not in (b.latitude, b.longitude)]
    by_name = {b.barangay_name.strip().lower(): b for b in located}

    barangays = [
        {
            "id": b.id,
            "name": b.barangay_name,
            "latitude": b.latitude,
            "longitude": b.longitude,
            "risk_level": risk_levels.get(b.barangay_name.strip().lower(), ""),
            "households": household_counts.get(b.barangay_name.strip().lower(), 0),
        }
        for b in located
    ]

    centers, centers_missing = [], []
    for c in EvacuationCenter.objects.order_by("barangay", "name"):
        home = by_name.get((c.barangay or "").strip().lower())
        exact = None not in (c.latitude, c.longitude)
        if not exact and not home:
            centers_missing.append(c.name)
            continue
        usable, reason = _center_eligibility(c)
        centers.append({
            "id": c.id,
            "name": c.name,
            "barangay": c.barangay,
            "latitude": c.latitude if exact else home.latitude,
            "longitude": c.longitude if exact else home.longitude,
            "approximate": not exact,
            "capacity": c.capacity,
            "occupancy": c.current_occupancy,
            "status": c.status,
            "eligible": usable,
            "ineligible_reason": reason,
        })

    # Risk areas come from pinned routes: a route whose route_status is a
    # risk level (safe .. critical) is drawn at the barangay it starts from.
    risk_areas = []
    for r in EvacuationRoute.objects.select_related("evacuation_center"):
        if r.route_status not in RISK_ORDER:
            continue
        home = by_name.get((r.start_location or "").strip().lower())
        if not home:
            continue
        risk_areas.append({
            "id": r.id,
            "barangay": home.barangay_name,
            "latitude": home.latitude,
            "longitude": home.longitude,
            "risk_level": r.route_status,
            "road_condition": r.road_condition,
            "disaster_type": "",
            "description": f"Route to {r.evacuation_center.name}",
        })

    return JsonResponse({
        "barangays": barangays,
        "centers": centers,
        "risk_areas": risk_areas,
        "missing_coordinates": {
            "barangays": [b.barangay_name for b in all_barangays if None in (b.latitude, b.longitude)],
            "centers": centers_missing,
        },
        "total_barangays": len(all_barangays),
    })


def _haversine_km(lat1, lng1, lat2, lng2):
    from math import radians, sin, cos, asin, sqrt
    p1, p2 = radians(lat1), radians(lat2)
    a = sin((p2 - p1) / 2) ** 2 + cos(p1) * cos(p2) * sin(radians(lng2 - lng1) / 2) ** 2
    return 2 * 6371.0088 * asin(sqrt(a))


@csrf_exempt
def drrm_set_risk_area(request):
    """POST {barangay, risk_level, road_condition?}: DRRM flags a barangay
    as a risk area from the evacuation map.

    risk_level is one of safe / low / medium / high / critical, or "none" to
    clear the flag. The change is applied to the pinned routes that start in
    that barangay, so the risk level (route_status) AND the road condition
    update together and the map redraws the shaded circle:

      * routes already start there  -> all of them are updated;
      * none do yet                 -> one route is created from the barangay
        to the nearest evacuation center, since the risk level lives on a
        route (see EvacuationRoute.route_status).

    "none" puts those routes back to route_status "active" and road_condition
    "clear", which removes the circle.
    """

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "message": "Invalid JSON body."}, status=400)

    barangay_name = (payload.get("barangay") or "").strip()
    risk_level = (payload.get("risk_level") or "").strip()
    road_condition = (payload.get("road_condition") or "").strip()

    if not barangay_name:
        return JsonResponse({"success": False, "message": "Barangay is required."}, status=400)

    barangay = next(
        (b for b in Barangay.objects.all() if b.barangay_name.strip().lower() == barangay_name.lower()),
        None,
    )
    if barangay is None:
        return JsonResponse({"success": False, "message": f"'{barangay_name}' isn't in the Barangay table."}, status=404)

    clearing = risk_level == "none"
    if not clearing and risk_level not in RISK_ORDER:
        return JsonResponse(
            {"success": False, "message": f"risk_level must be one of: {', '.join(RISK_ORDER)}, none."},
            status=400,
        )

    valid_conditions = dict(EvacuationRoute.ROAD_CONDITION_CHOICES)
    if clearing:
        road_condition = "clear"
    else:
        road_condition = road_condition or "clear"
        if road_condition not in valid_conditions:
            return JsonResponse(
                {"success": False, "message": f"road_condition must be one of: {', '.join(valid_conditions)}."},
                status=400,
            )

    key = barangay.barangay_name.strip().lower()
    routes = [
        r for r in EvacuationRoute.objects.select_related("evacuation_center")
        if (r.start_location or "").strip().lower() == key
    ]

    with transaction.atomic():
        if clearing:
            for r in routes:
                if r.route_status in RISK_ORDER:  # leave active / under_review / blocked alone
                    r.route_status = "active"
                r.road_condition = "clear"
                r.save(update_fields=["route_status", "road_condition"])
            return JsonResponse({
                "success": True,
                "barangay": barangay.barangay_name,
                "risk_level": "none",
                "road_condition": "clear",
                "routes_updated": len(routes),
                "route_created": False,
            })

        if routes:
            for r in routes:
                r.route_status = risk_level
                r.road_condition = road_condition
                r.save(update_fields=["route_status", "road_condition"])
            return JsonResponse({
                "success": True,
                "barangay": barangay.barangay_name,
                "risk_level": risk_level,
                "road_condition": road_condition,
                "routes_updated": len(routes),
                "route_created": False,
            })

        # No route starts here yet: create one to the nearest evacuation center.
        centers = list(EvacuationCenter.objects.all())
        if not centers:
            return JsonResponse(
                {"success": False, "message": "Register an evacuation center first — a risk area is stored on a route to a center."},
                status=400,
            )

        def center_point(c):
            if None not in (c.latitude, c.longitude):
                return c.latitude, c.longitude
            if (c.barangay or "").strip().lower() == key and None not in (barangay.latitude, barangay.longitude):
                return barangay.latitude, barangay.longitude
            return None

        def distance_to(c):
            pt = center_point(c)
            if pt is None or None in (barangay.latitude, barangay.longitude):
                return float("inf")
            return _haversine_km(barangay.latitude, barangay.longitude, pt[0], pt[1])

        # Prefer a center in the same barangay, then the nearest open one, then the nearest.
        same = [c for c in centers if (c.barangay or "").strip().lower() == key]
        pool = same or [c for c in centers if c.status == "open"] or centers
        target = min(pool, key=distance_to)

        route_kwargs = {}
        km = distance_to(target)
        if km != float("inf"):
            road_km = km * 1.3  # straight line -> rough road length
            route_kwargs["route_distance"] = f"{road_km:.1f} km"
            route_kwargs["estimated_time"] = f"{max(1, round(road_km / 25 * 60))} mins"

        EvacuationRoute.objects.create(
            evacuation_center=target,
            start_location=barangay.barangay_name,
            road_condition=road_condition,
            route_status=risk_level,
            **route_kwargs,
        )

    return JsonResponse({
        "success": True,
        "barangay": barangay.barangay_name,
        "risk_level": risk_level,
        "road_condition": road_condition,
        "routes_updated": 0,
        "route_created": True,
        "center": target.name,
    }, status=201)


def _serialize_new_center(c):
    """Matches the shape drrm_map() already returns per-center, so the
    frontend's optimistic UI (and any code that reuses that shape) works
    the same right after creation as it does after a page reload."""
    usable, reason = _center_eligibility(c)
    return {
        "id": c.id,
        "name": c.name,
        "barangay": c.barangay,
        "latitude": c.latitude,
        "longitude": c.longitude,
        "approximate": False,
        "capacity": c.capacity,
        "occupancy": c.current_occupancy,
        "status": c.status,
        "eligible": usable,
        "ineligible_reason": reason,
    }


@csrf_exempt
def drrm_add_evacuation_center(request):
    """POST {name, barangay, latitude, longitude, capacity?, status?}:
    DRRM pins a new evacuation center on the map. Matches the
    EvacuationCenter model exactly — capacity defaults to 0 and status
    defaults to 'open' if omitted, current_occupancy always starts at 0
    for a brand-new center."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    name = (payload.get("name") or payload.get("center_name") or "").strip()
    barangay = _match_barangay(payload.get("barangay"))
    latitude = payload.get("latitude")
    longitude = payload.get("longitude")
    capacity = payload.get("capacity")
    status = (payload.get("status") or "open").strip()

    if not name:
        return JsonResponse({"message": "Center name is required."}, status=400)
    if not barangay:
        return JsonResponse({"message": "A valid barangay is required."}, status=400)

    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return JsonResponse({"message": "Click a location on the map to set the pin."}, status=400)

    valid_statuses = dict(EvacuationCenter.STATUS_CHOICES)
    if status not in valid_statuses:
        return JsonResponse({"message": f"status must be one of: {', '.join(valid_statuses)}."}, status=400)

    try:
        capacity = int(capacity) if capacity not in (None, "") else 0
        if capacity < 0:
            raise ValueError
    except (TypeError, ValueError):
        return JsonResponse({"message": "Capacity must be a non-negative whole number."}, status=400)

    center = EvacuationCenter.objects.create(
        name=name,
        barangay=barangay,
        latitude=latitude,
        longitude=longitude,
        capacity=capacity,
        status=status,
    )

    return JsonResponse({"success": True, "center": _serialize_new_center(center)}, status=201)


@csrf_exempt
def barangay_dashboard(request):
    """Real household registrations for Barangay Staff — specifically
    the ones a Purok President has already approved and forwarded, which
    Barangay Staff give final confirmation on before they become visible
    city-wide to CSWD/DRRM. Scoped to the staff account's barangay the
    same way purok_dashboard is (via First Name in Django admin)."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    username_param = (request.GET.get("username") or "").strip()
    barangay_override = (request.GET.get("barangay") or "").strip()

    valid_barangay = _barangay_for_username(username_param) or _match_barangay(barangay_override)

    if not valid_barangay:
        return JsonResponse({
            "barangay": "",
            "total_households": 0,
            "pending_confirmation": 0,
            "rejected_households": 0,
            "unregistered_households": 0,
            "households": [],
            "message": (
                "Couldn't determine this account's barangay. "
                "Set its First Name in Django admin > Users to its barangay (e.g. 'Tubod')."
            ),
        })

    households_qs = (
        Household.objects
        .filter(registration_complete=True, barangay__iexact=valid_barangay)
        .exclude(status="pending")  # Purok President hasn't reviewed these yet
        .prefetch_related("family_members")
        .order_by("-created_at")
    )

    # Evacuation center(s) of this barangay with the households currently
    # checked in, and the relief CSWD has released to this barangay.
    centers = list(EvacuationCenter.objects.filter(barangay__iexact=valid_barangay).order_by("id"))
    present_by_center = _center_household_stats([c.id for c in centers])
    centers_payload = []
    for c in centers:
        present = present_by_center.get(c.id, [])
        centers_payload.append({
            "id": c.id,
            "name": c.name,
            "occupancy": f"{c.current_occupancy} / {c.capacity}",
            "status": c.status,
            "households_in_center": len(present),
            "members_in_center": sum(h["members_present"] for h in present),
            "households": present,  # already ordered most-vulnerable first
        })

    # Relief the barangay gave to individual households — shown next to
    # each checked-in household and in the "Relief Given to Households" table.
    hh_relief_qs = list(
        ReliefDistribution.objects
        .filter(household__isnull=False, barangay__barangay_name__iexact=valid_barangay)
        .exclude(claim_status="cancelled")
        .select_related("household", "evacuation_center")
        .order_by("-distribution_date", "-id")[:100]
    )
    household_relief = [
        {
            "id": r.id,
            "tracking_number": r.tracking_number,
            "household_code": r.household.household_code,
            "family_name": r.household.full_name.split(" ")[-1] if r.household.full_name else r.household.household_code,
            "evacuation_center": r.evacuation_center.name if r.evacuation_center else "",
            "goods_type": r.get_goods_type_display(),
            "quantity": r.quantity_given,
            "claim_status": r.claim_status,
            "status": r.get_claim_status_display(),
            "date": _format_ph(r.distribution_date, "%b %d, %Y"),
            "claimed_at": _format_ph(r.claimed_at, "%b %d, %Y %I:%M %p"),
        }
        for r in hh_relief_qs
    ]
    # This is a separate, complete check of relief issued to the households
    # *currently present*. The table above shows just the latest 100 rows,
    # but using that truncated list to decide who is still waiting causes
    # older recipients to incorrectly re-enter the priority queue.
    present_codes = {
        h["household_code"] for center in centers_payload for h in center["households"]
    }
    relief_by_household = {}
    if present_codes:
        for relief in (
            ReliefDistribution.objects
            .filter(
                household__household_code__in=present_codes,
                barangay__barangay_name__iexact=valid_barangay,
            )
            .exclude(claim_status="cancelled")
            .select_related("household")
            .order_by("-distribution_date", "-id")
        ):
            relief_by_household.setdefault(relief.household.household_code, []).append(relief)

    for center in centers_payload:
        for h in center["households"]:
            recs = relief_by_household.get(h["household_code"], [])
            # An open allocation takes precedence over earlier receipts.
            # Expose the actual open release so the Barangay priority queue
            # can use the existing status-change endpoint (no new API).
            ready_release = next((r for r in recs if r.claim_status == "ready"), None)
            processing_release = next((r for r in recs if r.claim_status in ("processing", "pending")), None)
            active_release = ready_release or processing_release
            if ready_release:
                h["relief_status"] = "Ready for Pickup"
            elif processing_release:
                h["relief_status"] = "Processing"
            elif any(r.claim_status == "claimed" for r in recs):
                h["relief_status"] = "Relief Given"
            else:
                h["relief_status"] = "Not Yet Given"
            h["active_relief"] = (
                {
                    "id": active_release.id,
                    "tracking_number": active_release.tracking_number,
                    "claim_status": active_release.claim_status,
                }
                if active_release else None
            )
            last = active_release or (recs[0] if recs else None)
            h["relief_last"] = (
                f"{last.quantity_given}x {last.get_goods_type_display()} · {_format_ph(last.distribution_date, '%b %d, %Y')}"
                if last else ""
            )

    barangay_row = Barangay.objects.filter(barangay_name__iexact=valid_barangay).first()

    relief_releases = [
        {
            "id": r.id,
            "tracking_number": r.tracking_number,
            "evacuation_center": r.evacuation_center.name if r.evacuation_center else "",
            "households_served": r.households_served,
            "goods_type": r.get_goods_type_display(),
            "quantity": r.quantity_given,
            "claim_status": r.claim_status,
            "status": r.get_claim_status_display(),
            "remarks": r.remarks,
            "date": _format_ph(r.distribution_date, "%b %d, %Y"),
            "claimed_at": _format_ph(r.claimed_at, "%b %d, %Y %I:%M %p"),
        }
        for r in (
            ReliefDistribution.objects
            .filter(household__isnull=True, barangay__barangay_name__iexact=valid_barangay)
            .exclude(claim_status="cancelled")
            .select_related("evacuation_center")
            .order_by("-distribution_date", "-id")[:50]
        )
    ]

    # Vulnerability profiles (ERD: vulnerability_profiling) for this
    # barangay's confirmed households — recomputed from the latest member
    # flags, then read back ranked by priority.
    confirmed_qs = households_qs.filter(status="confirmed")
    for hh in confirmed_qs:
        sync_vulnerability_profile(hh)

    profile_rows = (
        VulnerabilityProfile.objects
        .filter(household__in=confirmed_qs)
        .select_related("household", "family_member", "disaster_type")
        .order_by("-priority_score", "household__full_name", "id")
    )
    vulnerability_profiles = []
    seen_households = set()
    for vp in profile_rows:
        if vp.household_id in seen_households:
            continue  # several active disasters share the same score; list each household once
        seen_households.add(vp.household_id)
        hh = vp.household
        vulnerability_profiles.append({
            "id": vp.id,
            "household_code": hh.household_code,
            "family_name": hh.full_name.split(" ")[-1] if hh.full_name else hh.household_code,
            "purok": hh.purok or "—",
            "flags": vp.flag_list,
            "priority_score": vp.priority_score,
            "priority_level": vp.priority_level,
            "key_member": vp.family_member.full_name if vp.family_member else "",
            "disaster": vp.disaster_type.disaster_type_name if vp.disaster_type else "",
            "members": hh.family_members.count(),
            "updated": _format_ph(vp.updated_at, "%b %d, %Y %I:%M %p"),
        })

    beneficiary = _priority_beneficiary_counts(confirmed_qs)
    vulnerability_summary = {
        "households": len(vulnerability_profiles),
        "senior_citizens": beneficiary["senior_citizens"],
        "pwd": beneficiary["pwd"],
        "pregnant": beneficiary["pregnant"],
        "children": beneficiary["children"],
        "high": sum(1 for v in vulnerability_profiles if v["priority_level"] == "High"),
        "medium": sum(1 for v in vulnerability_profiles if v["priority_level"] == "Medium"),
        "low": sum(1 for v in vulnerability_profiles if v["priority_level"] == "Low"),
    }

    data = {
        "barangay": valid_barangay,
        "vulnerability_summary": vulnerability_summary,
        "vulnerability_profiles": vulnerability_profiles,
        "evacuation_centers": centers_payload,
        "households_in_evacuation": sum(c["households_in_center"] for c in centers_payload),
        "relief_releases": relief_releases,
        "household_relief": household_relief,
        "relief_pool": _barangay_relief_pool(barangay_row) if barangay_row else {g: 0 for g in CURRENT_PACK_TYPES},
        # Legacy canned-only batches remain stored in historical records;
        # expose their unspent balance separately so it is never silently
        # turned into (or double-counted as) the modern Food Pack.
        "legacy_canned_balance": _barangay_legacy_canned_balance(barangay_row) if barangay_row else 0,
        "disaster_types": [
            {"id": dt.id, "name": dt.disaster_type_name, "status": dt.status}
            for dt in DisasterType.objects.filter(status="active").order_by("-start_date", "disaster_type_name")
        ],
        "relief_released": sum(
            r["quantity"] for r in relief_releases
        ),
        "total_households": households_qs.filter(status="confirmed").count(),
        "pending_confirmation": households_qs.filter(status="approved").count(),
        "rejected_households": households_qs.filter(status="rejected").count(),
        "unregistered_households": Household.objects.filter(
            registration_complete=False,
            barangay__iexact=valid_barangay,
        ).count(),
        "households": _serialize_households(households_qs, include_id_photo=True),
    }

    return JsonResponse(data)


@csrf_exempt
def barangay_confirm_household(request, household_code):
    """Persists a Barangay Staff member's confirm/reject decision on a
    household that a Purok President already approved. This is the last
    step before a household becomes visible to CSWD and DRRM."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST request required"}, status=405)

    try:
        data = json.loads(request.body)
        action = (data.get("action") or "").strip().lower()
        reviewer_username = (data.get("username") or "").strip()

        if action not in ("confirm", "reject"):
            return JsonResponse({
                "success": False,
                "message": "action must be 'confirm' or 'reject'."
            }, status=400)

        try:
            household = Household.objects.get(household_code=household_code)
        except Household.DoesNotExist:
            return JsonResponse({
                "success": False,
                "message": "Household not found."
            }, status=404)

        reviewer_barangay = _barangay_for_username(reviewer_username)
        if not reviewer_barangay:
            return JsonResponse({
                "success": False,
                "message": "Couldn't determine your assigned barangay. Please log in again."
            }, status=403)

        if household.barangay.lower() != reviewer_barangay.lower():
            return JsonResponse({
                "success": False,
                "message": "This household is registered under a different barangay."
            }, status=403)

        if household.status != "approved":
            return JsonResponse({
                "success": False,
                "message": "This household hasn't been approved by a Purok President yet."
            }, status=400)

        household.status = "confirmed" if action == "confirm" else "rejected"
        household.save()

        if household.status == "confirmed":
            sync_vulnerability_profile(household)

        return JsonResponse({
            "success": True,
            "household_code": household.household_code,
            "status": household.status,
        })

    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)


@csrf_exempt
def barangay_evacuation_dashboard(request):
    """Evacuation center info + today's check-ins for the GeoAid Staff
    mobile app's dashboard. Scoped to the staff account's barangay the
    same way barangay_dashboard is (via First Name in Django admin).
    Assumes one EvacuationCenter per barangay for now — if a barangay
    ever has more than one, this returns the first (lowest id)."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    from django.utils import timezone
    from .models import EvacuationCenter, Attendance, DisasterType

    username_param = (request.GET.get("username") or "").strip()
    valid_barangay = _barangay_for_username(username_param)

    if not valid_barangay:
        return JsonResponse({
            "message": "Couldn't determine this account's barangay. "
                       "Set its First Name in Django admin > Users to its barangay.",
        }, status=403)

    center = (
        EvacuationCenter.objects
        .filter(barangay__iexact=valid_barangay)
        .order_by("id")
        .first()
    )
    if not center:
        return JsonResponse({
            "message": f"No evacuation center is set up yet for {valid_barangay}.",
        }, status=404)

    # All centers for this barangay — the Evacuation Centers tab lists
    # every one of them (previously only "center" below was returned,
    # so a barangay with more than one center only ever showed the
    # oldest). Attendance/check-in scanning below still targets a single
    # center ("center", the oldest by id) — that flow is unchanged.
    all_centers_qs = EvacuationCenter.objects.filter(barangay__iexact=valid_barangay).order_by("id")
    present_by_center = _center_household_stats([c.id for c in all_centers_qs])
    evacuation_centers = [
        {
            "id": c.id,
            "name": c.name,
            "barangay": c.barangay,
            "occupancy": c.current_occupancy,
            "capacity": c.capacity,
            "status": c.status,
            "households_in_center": len(present_by_center.get(c.id, [])),
        }
        for c in all_centers_qs
    ]

    # PH date, not UTC/server date — otherwise "today" flips over at UTC
    # midnight (8am Philippine time), showing yesterday's check-ins as
    # today's for part of the morning.
    today = _to_ph(timezone.now()).date()
    # Only counts residents still checked in (not "everyone who ever
    # checked in today") — so this number goes back down when someone
    # checks out, matching how the occupancy bar already behaves.
    today_checkins = Attendance.objects.filter(
        evacuation_center=center,
        check_in_time__date=today,
        attendance_status="Present",
    ).count()

    recent = (
        Attendance.objects.filter(evacuation_center=center)
        .select_related("family_member", "household")
        .order_by("-check_in_time")[:25]
    )
    recent_checkins = [
        {
            "name": a.family_member.full_name,
            "household": f"{a.household.full_name} Household",
            "time": _format_ph(a.check_in_time, "%b %d, %Y %I:%M %p") if a.check_in_time else "",
        }
        for a in recent
    ]

    # Fuller list for the web dashboard's Attendance tab — same records,
    # more fields, shaped to match dashboard.jsx's attendanceRecords
    # (resident/household/center/disasterType/checkIn/checkOut/status).
    # "status" uses a hyphen ("checked-out") to match the
    # status-checked-out CSS class already defined in dashboard.css.
    all_records = (
        Attendance.objects.filter(evacuation_center=center)
        .select_related("family_member", "household", "disaster_type")
        .order_by("-check_in_time")[:50]
    )
    attendance_records = [
        {
            "resident": a.family_member.full_name,
            "household": f"{a.household.full_name} Household",
            "center": center.name,
            "disasterType": a.disaster_type.disaster_type_name if a.disaster_type else "—",
            "checkIn": _format_ph(a.check_in_time, "%b %d, %Y %I:%M %p") if a.check_in_time else "—",
            "checkOut": _format_ph(a.check_out_time, "%b %d, %Y %I:%M %p") if a.check_out_time else "—",
            "status": "present" if a.attendance_status == "Present" else "checked-out",
        }
        for a in all_records
    ]

    disaster_types = [
        {"id": dt.id, "name": dt.disaster_type_name}
        for dt in DisasterType.objects.filter(status="active").order_by("-start_date", "disaster_type_name")
    ]

    return JsonResponse({
        "staff_name": username_param,
        "evacuation_center": {
            "id": center.id,
            "name": center.name,
            "barangay": center.barangay,
            "occupancy": center.current_occupancy,
            "capacity": center.capacity,
            "status": center.status,
        },
        "evacuation_centers": evacuation_centers,
        "today_checkins": today_checkins,
        "recent_checkins": recent_checkins,
        "attendance_records": attendance_records,
        "disaster_types": disaster_types,
    })


@csrf_exempt
def attendance_scan(request):
    """POST body: { "username": "<staff username>", "qr_code": "<FamilyMember.qr_code>",
    "disaster_type_id": <optional int> }

    Looks up the resident by the QR token QRCodeScreen.js renders, finds
    the scanning staff member's assigned evacuation center (same
    barangay-scoping as barangay_dashboard), and toggles the resident
    checked-in / checked-out. Also keeps EvacuationCenter.current_occupancy
    in sync so the dashboard occupancy bar stays accurate. disaster_type_id
    (from the picker in ScannerScreen.js) is only applied on check-in,
    since a check-out updates the same Attendance row that was already
    tagged when the resident checked in."""

    from django.utils import timezone
    from .models import EvacuationCenter, Attendance, DisasterType

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST request required."}, status=405)

    try:
        data = json.loads(request.body)
        username_param = (data.get("username") or "").strip()
        qr_code = (data.get("qr_code") or "").strip()
        disaster_type_id = data.get("disaster_type_id")

        valid_barangay = _barangay_for_username(username_param)
        if not valid_barangay:
            return JsonResponse({
                "message": "Couldn't determine your assigned barangay. Please log in again.",
            }, status=403)

        center = (
            EvacuationCenter.objects
            .filter(barangay__iexact=valid_barangay)
            .order_by("id")
            .first()
        )
        if not center:
            return JsonResponse({
                "message": f"No evacuation center is set up yet for {valid_barangay}.",
            }, status=404)

        try:
            member = FamilyMember.objects.select_related("household").get(qr_code=qr_code)
        except FamilyMember.DoesNotExist:
            return JsonResponse({"message": "QR code not recognized."}, status=404)

        existing = (
            Attendance.objects.filter(
                family_member=member,
                evacuation_center=center,
                attendance_status="Present",
            )
            .order_by("-check_in_time")
            .first()
        )

        if existing:
            existing.check_out_time = timezone.now()
            existing.attendance_status = "Checked Out"
            existing.save()
            center.current_occupancy = max(0, center.current_occupancy - 1)
            center.save()
            return JsonResponse({
                "action": "checked_out",
                "member_name": member.full_name,
                "household_name": f"{member.household.full_name} Household",
                "time": _format_ph(existing.check_out_time, "%b %d, %Y %I:%M %p"),
            })

        disaster_type = DisasterType.objects.filter(id=disaster_type_id).first() if disaster_type_id else None

        record = Attendance.objects.create(
            family_member=member,
            household=member.household,
            evacuation_center=center,
            disaster_type=disaster_type,
            check_in_time=timezone.now(),
            attendance_status="Present",
        )
        center.current_occupancy += 1
        center.save()

        return JsonResponse({
            "action": "checked_in",
            "member_name": member.full_name,
            "household_name": f"{member.household.full_name} Household",
            "time": _format_ph(record.check_in_time, "%b %d, %Y %I:%M %p"),
            "disaster_type": disaster_type.disaster_type_name if disaster_type else "",
        })

    except Exception as e:
        return JsonResponse({"message": str(e)}, status=500)

@csrf_exempt
def purok_dashboard(request):
    """Real household registrations for the Purok President to review.
    Previously returned hardcoded demo families — now pulls from the
    Household/FamilyMember records created via register_resident +
    register_complete.

    Purok Presidents created via `create_purok_presidents` are scoped to
    one specific purok (Last Name in Django admin > Users), not just a
    barangay, so households_qs is filtered down to that purok
    automatically. The ?purok= query param is kept as a manual
    override/fallback for legacy accounts that aren't purok-scoped yet.

    TODO: flood_advisory still needs a real Advisory/Disaster model.
    """

    if request.method == "OPTIONS":
        return _cors_preflight()

    purok_filter = (request.GET.get("purok") or "").strip()
    username_param = (request.GET.get("username") or "").strip()
    # Kept as a manual override/fallback for testing, but the normal path
    # is deriving barangay from the logged-in username below.
    barangay_override = (request.GET.get("barangay") or "").strip()

    valid_barangay = _barangay_for_username(username_param) or _match_barangay(barangay_override)

    if not valid_barangay:
        return JsonResponse({
            "purok": purok_filter or "All Puroks",
            "barangay": "",
            "flood_advisory": False,
            "total_households": 0,
            "unregistered_households": 0,
            "households": [],
            "message": (
                "Couldn't determine this account's barangay. "
                "Set its First Name in Django admin > Users to its barangay (e.g. 'Tubod')."
            ),
        })

    # An account created by `create_purok_presidents` has its purok
    # pinned via Last Name — that takes priority over the query param
    # so one Purok President can never see another purok's households
    # just by changing the URL.
    assigned_purok = _purok_for_username(username_param, valid_barangay)
    effective_purok = assigned_purok or purok_filter

    households_qs = (
        Household.objects
        .filter(registration_complete=True)
        .prefetch_related("family_members")
        .order_by("-created_at")
    )
    households_qs = households_qs.filter(barangay__iexact=valid_barangay)
    if effective_purok:
        households_qs = households_qs.filter(purok__iexact=effective_purok)

    households = []
    for h in households_qs:
        flags = set()
        member_payload = []

        for m in h.family_members.all():
            tag = None
            if m.is_pwd:
                flags.add("PWD")
                tag = f"PWD - {m.pwd_detail}" if m.pwd_detail else "PWD"
            if m.is_pregnant:
                flags.add("Pregnant")
                tag = f"Pregnant - {m.pregnant_detail}" if m.pregnant_detail else "Pregnant"
            if m.is_elderly:
                flags.add("Elderly")
            if m.is_child_under5:
                flags.add("Child<5")

            member_payload.append({
                "name": m.full_name,
                "relation": m.relation,
                "age": m.age,
                "tag": tag,
                "id_photo": _id_photo_url(m),
            })

        households.append({
            "id": h.household_code,
            "family_name": h.full_name.split(" ")[-1] if h.full_name else "Household",
            "flags": sorted(flags),
            "address": h.address_line or "Address not provided",
            "purok": h.purok or "—",
            "barangay": h.barangay or "—",
            "gps_lat": h.gps_lat,
            "gps_lng": h.gps_lng,
            "submitted": _format_ph(h.created_at, "%b %d, %Y · %I:%M %p"),
            "status": h.status,
            "members": member_payload,
        })

    # Route info for this purok from the Purok table (Django admin > Puroks).
    purok_row = Purok.match(valid_barangay, effective_purok) if effective_purok else None
    purok_info = None
    if purok_row:
        purok_info = {
            "name": purok_row.purok_name,
            "route_description": purok_row.route_description,
            "route_distance": purok_row.route_distance,
            "estimated_time": purok_row.estimated_time,
            "latitude": purok_row.latitude,
            "longitude": purok_row.longitude,
        }

    data = {
        "purok": effective_purok or "All Puroks",
        "purok_info": purok_info,
        "barangay": valid_barangay,
        # TODO: replace with a real Advisory/Disaster model.
        "flood_advisory": False,
        "total_households": households_qs.count(),
        "unregistered_households": Household.objects.filter(
            registration_complete=False,
            barangay__iexact=valid_barangay,
        ).count(),
        "households": households,
    }

    return JsonResponse(data)


@csrf_exempt
def purok_review_household(request, household_code):
    """Persists a Purok President's approve/reject decision on a
    household registration. Called by PurokDashboard.jsx after the
    reviewer confirms the action in the confirmation modal."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST request required"}, status=405)

    try:
        data = json.loads(request.body)
        action = (data.get("action") or "").strip().lower()
        reviewer_username = (data.get("username") or "").strip()

        if action not in ("approve", "reject"):
            return JsonResponse({
                "success": False,
                "message": "action must be 'approve' or 'reject'."
            }, status=400)

        try:
            household = Household.objects.get(household_code=household_code)
        except Household.DoesNotExist:
            return JsonResponse({
                "success": False,
                "message": "Household not found."
            }, status=404)

        # A Purok President can only approve/reject households from their
        # own barangay, resolved from their username (same as the
        # dashboard listing above) rather than trusting a client-sent value.
        reviewer_barangay = _barangay_for_username(reviewer_username)
        if not reviewer_barangay:
            return JsonResponse({
                "success": False,
                "message": "Couldn't determine your assigned barangay. Please log in again."
            }, status=403)

        if household.barangay.lower() != reviewer_barangay.lower():
            return JsonResponse({
                "success": False,
                "message": "This household is registered under a different barangay."
            }, status=403)

        # If this reviewer account is scoped to one specific purok (via
        # create_purok_presidents), it can only act on households from
        # that purok — not just anywhere in the barangay.
        reviewer_purok = _purok_for_username(reviewer_username, reviewer_barangay)
        if reviewer_purok and household.purok.lower() != reviewer_purok.lower():
            return JsonResponse({
                "success": False,
                "message": "This household is registered under a different purok/zone."
            }, status=403)

        if household.status != "pending":
            return JsonResponse({
                "success": False,
                "message": "This household has already been reviewed."
            }, status=400)

        household.status = "approved" if action == "approve" else "rejected"
        household.save()

        return JsonResponse({
            "success": True,
            "household_code": household.household_code,
            "status": household.status,
        })

    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)

# ─────────────────────────────────────────────────────────────
# Resident app (GEOAID_resident) — households sign in with a mobile
# number + password rather than a staff username/group, so these
# don't go through authenticate()/GROUP_ROLE_MAP like login_user.
# ─────────────────────────────────────────────────────────────

@csrf_exempt
def register_resident(request):

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST request required"}, status=405)

    try:
        data = json.loads(request.body)

        full_name = (data.get("full_name") or "").strip()
        mobile_number = (data.get("mobile_number") or "").strip()
        password = data.get("password") or ""

        if not full_name or not mobile_number or not password:
            return JsonResponse({
                "success": False,
                "message": "Full name, mobile number, and password are required."
            }, status=400)

        if len(password) < 8:
            return JsonResponse({
                "success": False,
                "message": "Password must be at least 8 characters."
            }, status=400)

        if Household.objects.filter(mobile_number=mobile_number).exists():
            return JsonResponse({
                "success": False,
                "message": "An account with this mobile number already exists."
            }, status=409)

        household = Household(full_name=full_name, mobile_number=mobile_number)
        household.set_password(password)
        household.save()

        return JsonResponse({
            "success": True,
            "household_code": household.household_code,
            "full_name": household.full_name,
            "mobile_number": household.mobile_number,
        }, status=201)

    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)


@csrf_exempt
def login_resident(request):

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST request required"}, status=405)

    try:
        data = json.loads(request.body)

        mobile_number = (data.get("mobile_number") or "").strip()
        password = data.get("password") or ""

        try:
            household = Household.objects.get(mobile_number=mobile_number)
        except Household.DoesNotExist:
            return JsonResponse({
                "success": False,
                "message": "Invalid mobile number or password."
            }, status=401)

        if not household.check_password(password):
            return JsonResponse({
                "success": False,
                "message": "Invalid mobile number or password."
            }, status=401)

        if not household.registration_complete:
            return JsonResponse({
                "success": False,
                "status": "incomplete",
                "message": "Please finish Steps 2-4 of registration before logging in."
            }, status=403)

        if household.status == "pending":
            return JsonResponse({
                "success": False,
                "status": "pending",
                "message": "Your registration is still awaiting approval from your Purok President. You'll be able to log in once it's approved."
            }, status=403)

        if household.status == "rejected":
            return JsonResponse({
                "success": False,
                "status": "rejected",
                "message": "Your registration was flagged for correction by your Purok President. Please contact them or re-submit your details."
            }, status=403)

        return JsonResponse({
            "success": True,
            "household_code": household.household_code,
            "full_name": household.full_name,
            "mobile_number": household.mobile_number,
        })

    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)


@csrf_exempt
def register_complete(request):
    """Steps 2-4 of registration (Household / Members / Vulnerability),
    submitted together by Register.jsx's handleFinish once all four
    steps are filled in. Looks the household up by mobile_number (set
    in Step 1 via register_resident) and fills in address/dwelling
    fields, then (re)creates its FamilyMember rows."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST request required"}, status=405)

    try:
        # The resident app sends multipart: a "payload" JSON string plus one
        # "id_photo_<n>" file per member (n = the member's position in the
        # list). Plain JSON (no photos) is still accepted.
        if (request.content_type or "").startswith("multipart/"):
            data = json.loads(request.POST.get("payload") or "{}")
            member_photos = request.FILES
        else:
            data = json.loads(request.body)
            member_photos = {}

        mobile_number = (data.get("mobile_number") or "").strip()
        if not mobile_number:
            return JsonResponse({
                "success": False,
                "message": "mobile_number is required."
            }, status=400)

        try:
            household = Household.objects.get(mobile_number=mobile_number)
        except Household.DoesNotExist:
            return JsonResponse({
                "success": False,
                "message": "No account found for this mobile number. Complete Step 1 first."
            }, status=404)

        members_payload = data.get("members") or []
        if not members_payload:
            return JsonResponse({
                "success": False,
                "message": "At least one household member is required."
            }, status=400)

        photos_by_index = {}
        for idx, m in enumerate(members_payload):
            if not (m.get("full_name") or "").strip():
                return JsonResponse({
                    "success": False,
                    "message": "Every member needs a full name."
                }, status=400)
            try:
                int(m.get("age"))
            except (TypeError, ValueError):
                return JsonResponse({
                    "success": False,
                    "message": f"Invalid age for {m.get('full_name', 'a member')}."
                }, status=400)

            # ID photo: required for the Head, optional for everyone else.
            photo = member_photos.get(f"id_photo_{idx}")
            name = (m.get("full_name") or "").strip()
            if photo is None:
                if (m.get("relation") or "") == "Head":
                    return JsonResponse({
                        "success": False,
                        "message": f"Please add a photo of a valid ID for {name}."
                    }, status=400)
                continue
            if photo.size > 5 * 1024 * 1024:
                return JsonResponse({"success": False, "message": f"The ID photo for {name} must be 5 MB or smaller."}, status=400)
            if photo.content_type and photo.content_type not in ("image/jpeg", "image/jpg", "image/png", "image/webp"):
                return JsonResponse({"success": False, "message": f"The ID photo for {name} must be a JPG, PNG or WEBP."}, status=400)
            try:
                from PIL import Image as _PILImage
                _PILImage.open(photo).verify()  # really an image, not a renamed file
                photo.seek(0)
            except Exception:
                return JsonResponse({"success": False, "message": f"The ID photo for {name} isn't a valid image."}, status=400)
            photos_by_index[idx] = photo

        household.barangay = data.get("barangay") or ""
        household.purok = data.get("purok") or ""
        household.address_line = data.get("address_line") or ""
        household.landmark = data.get("landmark") or ""
        household.dwelling_type = data.get("dwelling_type") or ""
        household.gps_lat = data.get("gps_lat")
        household.gps_lng = data.get("gps_lng")
        household.registration_complete = True
        household.save()

        # Steps 3-4 are re-submitted together as one array each time,
        # so replace any previously-saved members rather than appending.
        household.family_members.all().delete()

        created = []
        for idx, m in enumerate(members_payload):
            created.append(FamilyMember.objects.create(
                household=household,
                id_photo=photos_by_index.get(idx),
                full_name=m.get("full_name").strip(),
                age=int(m.get("age")),
                relation=m.get("relation") or "Other",
                is_pwd=bool(m.get("is_pwd")),
                pwd_detail=(m.get("pwd_detail") or "").strip(),
                is_pregnant=bool(m.get("is_pregnant")),
                pregnant_detail=(m.get("pregnant_detail") or "").strip(),
                # Opaque per-member token for evacuation-center QR check-in.
                # Random/unguessable on purpose — never derived from name or
                # mobile number, since the QR code is shown/printed openly.
                qr_code=uuid.uuid4().hex,
            ))

        return JsonResponse({
            "success": True,
            "household_code": household.household_code,
            "member_count": len(created),
        }, status=201)

    except Exception as e:
        return JsonResponse({"success": False, "message": str(e)}, status=500)


def register_lookups(request):
    """Barangay + purok + dwelling type options for HouseholdStep.jsx's
    dropdowns. Barangay names come live from the Barangay table (Django
    admin > Barangays) — add or remove one there and it shows up here
    automatically, no code changes needed."""

    return JsonResponse({
        "barangays": list(Barangay.objects.order_by("barangay_name").values_list("barangay_name", flat=True)),
        "puroks": Purok.options(),
        "dwelling_types": [
            {"value": value, "label": label}
            for value, label in Household.DWELLING_TYPE_CHOICES
        ],
    })


@csrf_exempt
def resident_dashboard(request):

    if request.method == "OPTIONS":
        return _cors_preflight()

    mobile_number = request.GET.get("mobile_number", "")

    try:
        household = Household.objects.get(mobile_number=mobile_number)
    except Household.DoesNotExist:
        return JsonResponse({
            "success": False,
            "message": "Household not found."
        }, status=404)

    if household.status not in ("approved", "confirmed"):
        return JsonResponse({
            "success": False,
            "status": household.status,
            "message": "Your registration is not yet approved by your Purok President."
        }, status=403)

    members = []
    for member in household.family_members.all():
        flags = []
        if member.is_pwd:
            flags.append("PWD")
        if member.is_pregnant:
            flags.append("Pregnant")
        if member.is_elderly:
            flags.append("Elderly")
        if member.is_child_under5:
            flags.append("Child<5")

        members.append({
            "id": member.id,
            "name": member.full_name,
            "role": "Head of Household" if member.relation == "Head" else member.relation,
            "flags": flags,
            # Sent as "qr_token" to match what QRCodeScreen.js expects.
            "qr_token": member.qr_code,
        })

    household_name = f"{household.full_name.split(' ')[-1]} Household" if household.full_name else "Household"

    # Nearest evacuation center by Haversine distance (same helper DRRM uses)
    # (_nearest_route_from_point / routing.py) starting from the
    # household's saved location — no live GPS fix available on this
    # endpoint, so the map screen (which does have GPS) is what refines
    # this further and draws the actual path.
    nearest_center = None
    lat, lng, _source = _household_location(household)
    if lat is not None:
        recommended, _alternatives, _message = _nearest_route_from_point(lat, lng)
        if recommended:
            c = recommended["center"]
            nearest_center = {
                # distance_km / walk_minutes are the straight-line (Haversine)
                # distance from the household's SAVED location (or barangay
                # centroid), not live-GPS road distance. The map screen shows
                # mapped-road distance from live GPS; the two can differ.
                "distance_basis": "straight_line",
                "start_source": _source,
                "id": c["id"],
                "name": c["name"],
                "distance_km": recommended["distance_km"],
                "walk_minutes": recommended["est_minutes"],
                "status": c["status"],
                "occupancy": c["occupancy"],
                "capacity": c["capacity"],
            }

    if nearest_center is None:
        # Fall back to a placeholder only when no route/coordinates exist
        # yet (e.g. DRRM hasn't pinned any evacuation routes), so the Home
        # screen still has something sensible to show.
        nearest_center = {
            "name": "Tibanga Gymnasium",
            "distance_km": None,  # no route computed: do not invent a distance
            "walk_minutes": None,
            "distance_basis": "unavailable",
            "status": "open",
            "occupancy": 87,
            "capacity": 300,
        }

    data = {
        "household_id": household.id,
        "household_name": household_name,
        "unread_alerts": 2,
        # TODO: replace with a real Advisory/Disaster model + geo lookup.
        "advisory": {
            "title": "Flood Advisory — Tibanga",
            "body": "PAGASA: Heavy rainfall expected. Prepare go-bag. Issued 7:45 AM",
        },
        "nearest_center": nearest_center,
        "members": members,
    }

    return JsonResponse(data)


@csrf_exempt
def resident_registration_status(request):
    """Used by RegistrationStatusScreen.js — returns the household's
    current review status (pending / approved / confirmed / rejected)
    plus the basic household details the screen displays."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    mobile_number = (request.GET.get("mobile_number") or "").strip()

    household = Household.objects.filter(mobile_number=mobile_number).first()
    if not household:
        return JsonResponse({"success": False, "message": "Household not found."}, status=404)

    return JsonResponse({
        "success": True,
        "status": household.status,
        "household": {
            "household_code": household.household_code,
            "barangay": household.barangay,
            "purok": household.purok,
            "submitted": _format_ph(household.created_at, "%b %d, %Y"),
        },
    })


@csrf_exempt
def resident_relief_distribution(request):
    """Used by ReliefDistributionScreen.js — the household's relief
    releases (ReliefDistribution). Inventory/stock levels are CSWD-side
    only and are intentionally not exposed here. Cancelled releases are
    hidden from the resident."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    mobile_number = (request.GET.get("mobile_number") or "").strip()

    household = Household.objects.filter(mobile_number=mobile_number).first()
    if not household:
        return JsonResponse({"success": False, "message": "Household not found."}, status=404)

    # The releases the barangay gave to this household (barangay-level
    # batches are not shown to residents).
    records = list(
        ReliefDistribution.objects
        .filter(household=household)
        .exclude(claim_status="cancelled")
        .select_related("barangay")
        .order_by("-distribution_date", "-id")
    )

    def _serialize(r):
        return {
            "id": r.id,
            "date": _format_ph(r.distribution_date, "%b %d, %Y"),
            "goods_type": r.get_goods_type_display(),
            "quantity": r.quantity_given,
            "status": r.claim_status,
            "distributed_by": r.distributed_by,
            "tracking_number": r.tracking_number,
            "remarks": r.remarks,
            "claimed_at": _format_ph(r.claimed_at, "%b %d, %Y %I:%M %p"),
            # Barangay-level releases are marked received by CSWD, so the
            # resident has nothing to confirm on those.
            "scope": "household" if r.household_id else "barangay",
            "barangay": r.barangay.barangay_name if r.barangay else "",
        }

    history = [_serialize(r) for r in records]
    last_claimed = next((r for r in records if r.claim_status == "claimed"), None)

    # Headline status for the top card: something to pick up first, then
    # something being prepared, then what was already received. Only the
    # household's own "ready" releases show as "ready" (that is what
    # triggers the app's confirm button); barangay-level ones show as
    # "processing" until CSWD marks them received.
    if any(r.claim_status == "ready" and r.household_id for r in records):
        status = "ready"
    elif any(r.claim_status in ("processing", "pending", "ready") for r in records):
        status = "processing"
    elif last_claimed:
        status = "received"
    elif household.status == "confirmed":
        status = "pending"  # eligible, waiting for an allocation
    else:
        status = "not_eligible"

    return JsonResponse({
        "success": True,
        "status": status,
        "last_distribution": _serialize(last_claimed) if last_claimed else None,
        "distribution_history": history,
    })


@csrf_exempt
def resident_confirm_relief(request):
    """Used by ReliefDistributionScreen.js — the resident confirms in the
    app that their household received the relief goods. Only a release
    CSWD has marked "ready" for pickup can be confirmed (not one that is
    still processing), and only by the household it belongs to."""

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    mobile_number = (payload.get("mobile_number") or "").strip()
    household = Household.objects.filter(mobile_number=mobile_number).first()
    if not household:
        return JsonResponse({"success": False, "message": "Household not found."}, status=404)

    try:
        relief_id = int(payload.get("id"))
    except (TypeError, ValueError):
        return JsonResponse({"success": False, "message": "A valid relief release id is required."}, status=400)

    with transaction.atomic():
        relief = (
            ReliefDistribution.objects.select_for_update()
            .filter(id=relief_id, household=household).first()
        )
        if not relief:
            return JsonResponse({"success": False, "message": "Relief release not found."}, status=404)

        if relief.claim_status == "claimed":
            return JsonResponse({"success": False, "message": "You already confirmed receiving this relief."}, status=400)

        if relief.claim_status == "cancelled":
            return JsonResponse({"success": False, "message": "This relief release was cancelled."}, status=400)

        if relief.claim_status != "ready":
            return JsonResponse({
                "success": False,
                "message": "Your relief is still being processed. You can confirm receipt once CSWD marks it Ready for Pickup.",
            }, status=400)

        relief.claim_status = "claimed"
        relief.claimed_at = timezone.now()
        relief.status_updated_by = "resident"
        relief.save()

    return JsonResponse({
        "success": True,
        "message": "Thank you! Your relief receipt has been confirmed.",
        "relief": {
            "id": relief.id,
            "status": relief.claim_status,
            "claimed_at": _format_ph(relief.claimed_at, "%b %d, %Y %I:%M %p"),
        },
    })

def _serialize_profile(household, request=None):
    """Serialize resident profile data for ProfileScreen."""

    members = []

    for member in household.family_members.all():

        flags = []

        if member.is_pwd:
            flags.append("PWD")

        if member.is_pregnant:
            flags.append("Pregnant")

        if member.is_elderly:
            flags.append("Elderly")

        if member.is_child_under5:
            flags.append("Child<5")

        image_url = None

        if member.image:
            try:
                image_url = member.image.url

                if request is not None:
                    image_url = request.build_absolute_uri(
                        image_url
                    )

            except Exception:
                image_url = None

        members.append({
            "id": member.id,
            "full_name": member.full_name,

            "relation":
                "Head of Household"
                if member.relation == "Head"
                else member.relation,

            "age": member.age,

            "flags": flags,

            "image": image_url,
        })

    return {
        "household_code":
            household.household_code,

        "barangay":
            household.barangay,

        "purok":
            household.purok,

        "status":
            household.status,

        "full_name":
            household.full_name,

        "mobile_number":
            household.mobile_number,

        "address_line":
            household.address_line,

        "landmark":
            household.landmark,

        "members":
            members,
    }

@csrf_exempt
def resident_profile(request):
    """Used by ProfileScreen.js — the resident's household profile.
    Works for every registration status (pending / approved / confirmed /
    rejected), unlike resident_dashboard, so residents can always see
    where their registration stands."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "GET":
        return JsonResponse({"message": "GET required."}, status=405)

    mobile_number = (request.GET.get("mobile_number") or "").strip()
    household = (
        Household.objects.filter(mobile_number=mobile_number)
        .prefetch_related("family_members")
        .first()
    )
    if not household:
        return JsonResponse({"success": False, "message": "Household not found."}, status=404)

    return JsonResponse(
    _serialize_profile(
        household,
        request=request
    )
)


@csrf_exempt
def resident_profile_update(request):
    """Used by ProfileScreen.js — updates full name, address and landmark.
    The mobile number is the resident's login ID, so it is never changed
    here even if the app sends a different one."""

    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method != "POST":
        return JsonResponse({"message": "POST required."}, status=405)

    try:
        payload = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"message": "Invalid JSON body."}, status=400)

    mobile_number = (payload.get("mobile_number") or "").strip()
    household = (
        Household.objects.filter(mobile_number=mobile_number)
        .prefetch_related("family_members")
        .first()
    )
    if not household:
        return JsonResponse({"success": False, "message": "Household not found."}, status=404)

    if "full_name" in payload:
        full_name = (payload.get("full_name") or "").strip()
        if not full_name:
            return JsonResponse({"message": "Full name can't be empty."}, status=400)
        if len(full_name) > 150:
            return JsonResponse({"message": "Full name is too long (150 characters max)."}, status=400)
        household.full_name = full_name

    for field in ("address_line", "landmark"):
        if field in payload:
            value = (payload.get(field) or "").strip()
            if len(value) > 255:
                return JsonResponse({"message": f"{field.replace('_', ' ').capitalize()} is too long (255 characters max)."}, status=400)
            setattr(household, field, value)

    household.save()
    return JsonResponse(
    _serialize_profile(
        household,
        request=request
    )
)


# =====================================================================
# PDF REPORTS  (paste at the very bottom of views.py)
# =====================================================================

from pathlib import Path
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.utils import ImageReader
from reportlab.platypus import HRFlowable, Image as RLImage

# ------------------------------------------------------------------ styles
NAVY = colors.black  # kept as a name; the report is black on white
TEAL = colors.HexColor("#1B8A8F")
LIGHT = colors.white
GREY = colors.HexColor("#333333")
LINE = colors.HexColor("#222222")
RED = colors.HexColor("#B42318")
ACCENT = colors.black

_base = ParagraphStyle("b", fontName="Helvetica", fontSize=9.5, leading=14,
                       textColor=colors.black)
H1 = ParagraphStyle("h1", parent=_base, fontName="Helvetica-Bold", fontSize=10.5,
                    leading=14, textColor=colors.black, spaceBefore=14, spaceAfter=2)
CELL = ParagraphStyle("c", parent=_base, fontSize=8.3, leading=11)
CELLB = ParagraphStyle("cb", parent=CELL, fontName="Helvetica-Bold", textColor=colors.black, alignment=TA_CENTER)
NOTE = ParagraphStyle("n", parent=_base, fontSize=8.5, leading=12, textColor=GREY)

PAGE_W = A4[0] - 36 * mm  # usable width


def _p(text, style=_base):
    return Paragraph(escape(str(text)) if text is not None else "", style)


def _table(head, rows, widths, empty="No records."):
    if not rows:
        return _p(empty, NOTE)
    data = [[Paragraph(escape(h), CELLB) for h in head]]
    data += [[Paragraph(escape(str(c)), CELL) for c in r] for r in rows]
    t = Table(data, colWidths=[w * PAGE_W for w in widths], repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, LINE),
        ("LINEBELOW", (0, 0), (-1, 0), 1.0, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    return t


def _kpis(pairs):
    """Row of big-number boxes: [(label, value), ...]"""
    n = len(pairs)
    cells = [[Paragraph(
        f'<font size="16" color="#000000"><b>{escape(str(v))}</b></font><br/>'
        f'<font size="7.5" color="#333333">{escape(l)}</font>',
        ParagraphStyle("k", parent=_base, leading=20, alignment=1)) for l, v in pairs]]
    t = Table(cells, colWidths=[PAGE_W / n] * n)
    t.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.6, LINE), ("INNERGRID", (0, 0), (-1, -1), 0.6, LINE),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
        ("TOPPADDING", (0, 0), (-1, -1), 8), ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    return t


import threading

_section_state = threading.local()


def _roman(n):
    out = ""
    for value, sym in ((10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I")):
        while n >= value:
            out += sym
            n -= value
    return out


# ---- optional report period (date picker) --------------------------------
# build_report_pdf() stores the chosen range here for the duration of one
# report (per thread); the sec_* functions read it. None = no filter.
def _set_report_range(date_from, date_to):
    _section_state.range = (date_from, date_to) if (date_from or date_to) else None


def _report_range():
    return getattr(_section_state, "range", None)


def _range_bounds():
    """(start, end) timezone-aware datetimes, start inclusive / end exclusive,
    in Philippine time -- or (None, None) when no period was picked."""
    import datetime as _dt
    rng = _report_range()
    if not rng:
        return None, None
    d_from, d_to = rng
    start = _dt.datetime.combine(d_from, _dt.time.min, tzinfo=PH_TZ) if d_from else None
    end = _dt.datetime.combine(d_to + _dt.timedelta(days=1), _dt.time.min, tzinfo=PH_TZ) if d_to else None
    return start, end


def _in_range(qs, field):
    """Filters a queryset on a DateTimeField to the picked period."""
    start, end = _range_bounds()
    if start:
        qs = qs.filter(**{f"{field}__gte": start})
    if end:
        qs = qs.filter(**{f"{field}__lt": end})
    return qs


def _in_date_range(qs, field):
    """Same, for a plain DateField."""
    rng = _report_range()
    if not rng:
        return qs
    d_from, d_to = rng
    if d_from:
        qs = qs.filter(**{f"{field}__gte": d_from})
    if d_to:
        qs = qs.filter(**{f"{field}__lte": d_to})
    return qs


def _period_text():
    """'Nov 01, 2026 to Nov 30, 2026' (or 'From ...' / 'Up to ...'), or ''."""
    rng = _report_range()
    if not rng:
        return ""
    d_from, d_to = rng
    f = lambda d: d.strftime("%b %d, %Y")
    if d_from and d_to:
        return f"{f(d_from)} to {f(d_to)}" if d_from != d_to else f(d_from)
    return f"From {f(d_from)}" if d_from else f"Up to {f(d_to)}"


def _section(title, *flowables):
    """Numbered section (I., II., ...). The counter is reset for every report
    by build_report_pdf and is per-thread, so concurrent requests don't mix."""
    n = getattr(_section_state, "n", 0) + 1
    _section_state.n = n
    heading = Paragraph(f"{_roman(n)}.&nbsp;&nbsp;{escape(title.upper())}", H1)
    rule = HRFlowable(width="100%", thickness=0.6, color=colors.black, spaceBefore=0, spaceAfter=5)
    return [KeepTogether([heading, rule] + list(flowables[:1]))] + list(flowables[1:])

@csrf_exempt
def resident_member_photo(request):
    """
    Upload or replace the profile picture of a household member.
    """

    if request.method == "OPTIONS":
        return _cors_preflight()

    if request.method != "POST":
        return JsonResponse(
            {
                "success": False,
                "message": "POST request required.",
            },
            status=405,
        )

    try:
        mobile_number = (
            request.POST.get("mobile_number") or ""
        ).strip()

        member_id = (
            request.POST.get("member_id") or ""
        ).strip()

        image = request.FILES.get("image")

        # ----------------------------------------------
        # VALIDATION
        # ----------------------------------------------

        if not mobile_number:
            return JsonResponse(
                {
                    "success": False,
                    "message": "mobile_number is required.",
                },
                status=400,
            )

        if not member_id:
            return JsonResponse(
                {
                    "success": False,
                    "message": "member_id is required.",
                },
                status=400,
            )

        if not image:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Please select an image.",
                },
                status=400,
            )

        # Limit image to 5 MB
        if image.size > 5 * 1024 * 1024:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Image must be 5 MB or smaller.",
                },
                status=400,
            )

        allowed_content_types = [
            "image/jpeg",
            "image/jpg",
            "image/png",
            "image/webp",
        ]

        if (
            image.content_type
            and image.content_type
            not in allowed_content_types
        ):
            return JsonResponse(
                {
                    "success": False,
                    "message":
                        "Only JPG, PNG, and WEBP images are allowed.",
                },
                status=400,
            )

        # ----------------------------------------------
        # FIND HOUSEHOLD
        # ----------------------------------------------

        try:
            household = Household.objects.get(
                mobile_number=mobile_number
            )

        except Household.DoesNotExist:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Household not found.",
                },
                status=404,
            )

        # ----------------------------------------------
        # FIND MEMBER
        #
        # Important:
        # Restrict the query to the resident's household
        # so they cannot change another household's image.
        # ----------------------------------------------

        try:
            member = FamilyMember.objects.get(
                id=member_id,
                household=household,
            )

        except FamilyMember.DoesNotExist:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Family member not found.",
                },
                status=404,
            )

        # ----------------------------------------------
        # DELETE PREVIOUS PHOTO
        # ----------------------------------------------

        if member.image:
            try:
                member.image.delete(save=False)
            except Exception:
                pass

        # ----------------------------------------------
        # SAVE NEW PHOTO
        # ----------------------------------------------

        member.image = image

        member.save(
            update_fields=["image"]
        )

        image_url = None

        if member.image:
            image_url = request.build_absolute_uri(
                member.image.url
            )

        return JsonResponse(
            {
                "success": True,
                "message":
                    "Profile photo updated successfully.",
                "member_id": member.id,
                "image": image_url,
            }
        )

    except Exception as e:
        return JsonResponse(
            {
                "success": False,
                "message": str(e),
            },
            status=500,
        )
# Built-in copy of the CSWD logo so reports never depend on a file being
# placed correctly. A file at assets/cswd_logo.png (next to views.py) takes
# priority if you want to swap in a higher-resolution version.
_CSWD_LOGO_B64 = (
    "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"
)


# Built-in copy of the City of Iligan seal (shown on every report).
_CITY_SEAL_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAQQAAAEECAMAAAD51ro4AAAAwFBMVEX//////v///7z//wT//wH//gH//wD+///+/v/+/v7+/p/+"
    "/wP+/wL+/wH+/gL8//78/y/9/gL8/gL5/zzc/1b9/f39/fv8/Pv6/Pv8+/v5+vn5+Pn6+j/6+gr7+wb9/QL5/AL6+gLy+Pbl+PXv"
    "+RPh7H3M1IIl4mMB5VGos2NaoUx3fkZfbjdhRisXXisnOx4cKBfcDgtoEQ0OFA4ICgr8AwP8AQP+AAP+AAL9AAL+AAH7AALbAwMW"
    "AwYBAQ4BAQHbkR+UAABgMklEQVR42uV9CUOjaNY1DmUlvImS0EJYiiVApxoBoQR3Tf7/v/rOuQ+JUaNW9XS/0/N+zFSX5RLD4S7n"
    "Ls+9mvYfvgzDeP7HES7DePGp/w8uw/7/7Y61vWc8Ho0Nw36++CV+6v8+JHK34zH/e/Drju97vue67oJoHP0fgWS4CQd3dGQ4ju/6"
    "ruPIp0ajUZBm+1fqbg2DZjgAwvUNW5OfN/7bVd62F7bjOF6g7t3Bna+KomzappWrU5f6R1OVxQpwpA7ve+EHnmcbC9v4bzcAxiLw"
    "eP+Gg4e9Kuumabq2aeoKV1mWxXDhwxKfqeWrbVOXxIKgLezFwv7vdRhi7/yAH3pZVtR46Lg7POscVxhGka5PdF7WZIIPLF0Pw5Bf"
    "Axx103Z9W0EsCODC9f5bxcFZuDb/gvjXEHV1+7hP3PtkkiyTJF4uoyhaLmP+JwIquKwEfyswyooaUwMI3j9g+G8SAMPwDNuHNuMf"
    "UAA800bdv2WpG43j4yRJ5F4hEPhwqQMZJRhxjK/wk1MIhiDRdi2UIxUb4Ro27eo/XzdsW1t4ge9QBEoCgPufhYnc/jKOlzFu9DSK"
    "dTz1k69fvnzV9S/6JI706XQ6OTmZQyziJfFZJmGYhLNZnhdV07dl8S+RB99Z/Ff4g8DFg8qKqu2bUhTAkkceLSHsUIJoPp8r5d9d"
    "yUkUQUcm0+k8jvH9SRjHkAaAtqT66JCIpuuqAhbCCDyQrH+4JOBREQFYgRoIRCGEPYyU0vPucGe6ZVlJXg0uEk6yr/KTMNmCECWC"
    "S3TCnyV4+ElIBHDgaxYZZC3w/6kGgu4QYkBDULabpjjLw4jPP7LwPJPtk5/lYWIlll50m/UG13qNv5vcegZBD2s6kXwC8JZKhCLo"
    "BsDLz4qma0rAoPnOeAxS9Q8jBMZiYcASEAHcA7VgJm8/SSZxuAyp163Y+m85DN9ymrebvicAfQ85z5PQOsFlWcexnreAZ10QgiT/"
    "hldKlmJQIuUzGohYphlpEDjkUcY/CAQ7WAS0hSVvKQ91kXso/0SHB8zzGg9+zXvra1iASIGw7kmXwJfyJA7nAwgArF336y6H/Qzz"
    "pq1KfJVXoi7i2XVlZmp+6tuwlP8gELxFoAWrqqMQwAxQESYw9sf6EiJdtOt1T9nv8fSbHMKvCwjt2W9QDh2WQo+Iwcn8JE6ivMM3"
    "t7m1XEJpICxtrieAE24jOoXDoMmA16ngNd1g8Y+RBISFeB4pFbbAGxZHADcIqw6vB/KDu8KzbesaWGz6TQVzeSwgdPlvs2/f8Myj"
    "+ZdYQPiKB15ATTZ1bsGalBtBTY/hP0/JpCYiDEn4raz7ZuVr9mL8H7/9ETQA18IgBD0YAamveAMIM4ghH3KSN4BgXZ/hCTZrkXRY"
    "gLzZqQMEPky+6qe8YEPCEoKwrmg68pogVFYMizmdHlukDhHZQ06v2fR14Wi+b4//s67iyMCbSAPNhxRU9Pd8i3j2c5p6UXKQvxx3"
    "i8c5o59r5Aa3IAwOogEI0ymjiOMwPM0rfk+ZwyFQXDZdbonn0K15pCfkHTQP+OqsIAypk6ae/R8NsGzPSw0jq+Hq8yRPrGV0QhM+"
    "2YJwEsVhCVuwKckZk7DaCCAw+wSBlhIX/h2RNev6Kb6L4kLngNss+JMNbIy83lLHF2sY1kiZSPjMvO7rTHPS4D+ZILVhnw14BHln"
    "UITlNIQPA/c5HUCYLhN5sn2Z0OdH0Pc1LF2cQNKBQlNJRJ0zZhBJwKt8a+k4cx22pKIeUTGIgQXOlJfrdVeXiR6SSi5DKgU8heb8"
    "pxTCAAyeY2TVhuYQ7ygkvyvqfg2jtpUEcoRK6Tggwpum5Yf74w3iMRcz+pLIio8VCHyZsw4q0oJDKl+5hgyFjDtP9HBrXmBUouVc"
    "kdAcmlimmgRsR//rTnER2AHsYdfi/mAHdHAb8fEwd/B78+OvYu7jUC/XSgXAdiwxCm3Opwx17wvcWBTLg1ZXJMLCb+dzJ7kQwhDD"
    "RVrgTnCZcJolbS+cR6InwkThmFeaE3g2lPN/2Vl4QaCJMQhpDJeJyLu4tzLagTCdhrrcFW6cskI2yPtKBAR8J37UsnYYwIbkJfRk"
    "U4eIIUqajAb8OZ7M59NkGeOHNgIQ4DydW0JIYYloGqrMcdwg+F+mTgbIUQFjAJ+FJ3UisU4Skt1sislyJwmJ3DigAfGDh9s9ZiUJ"
    "pQ68nuWAHhXaQy4Bu0ipgYOEcYgAwhw3TGXqRT8Yilm6/jWhLQ4nYdG0cJeBsfhfzEBB8MbOCso4kxhJn4G8lBT4Ao+3z6fRFgTm"
    "UWgUoAPFt99+K8RFlvSbBAF3CAma6FsQphHYUE2/WerLiODBfjCG1EGqo6VekXq3pFEA5LezojibMU8HnQhnVQc/Efju/woKBgyx"
    "7QaaU2yab0Jd4KpwcxDcIp8xOATNBQinx8Dgi5VE4g7Jkeqq7ngXtGtLSvYGD/y1JIRi+2Aslsq1NmewnJC1cKnTeW56MYtLnRFZ"
    "1zWAHl9eLpcWOEhHYXBtw/z7TaLt+Qtag678DbcwX4oEU0w3XXVGEEhzwZb0L7hOSPqpJGvFi3oquU7pyeEaQTEta88kAARrCJ8m"
    "cKL8oa6WvAypYlL2jDmLE/qEqpUgfMO8jeQll7S1dWbAPrrG364Ivuf6WtGDAkIORBvUW+p4g3hWzA7sQJgijpwnedHKOyZHgCGN"
    "IT0SB1EOXoGA7y3KGuFFTEdD5elVhg4yUtPN1N9oZioVjNGGimkGo+aPtt1KM7wj4+8WBIiBnZb4zSRt8Fq0iLghwkAeLLFP8gwC"
    "b415AEknUHpzHZzAiiaWFS2XJ5JmetYHfDLMZwKPjpekAIkMITgNKU+0pTMYlLIXDLqmpbmBbCGwwo+CUK7JGf5uSXA8qAItIrkP"
    "yE/J5wCfRTdFjcV7qmbwkFsQyIAiEghe3/C9UHb95DjWl6wyEIt9EJhkXeKh6oiok/yMmZheVK0vw9/oH3HD4ZBxAB/hdygSApGK"
    "qTI52Gtm/K380XNsL3BWXSOZMzBX/M41uX0s1K1+YqiMT1jLE/1UP1FEYTq1GDZA8E++6hJhTr7C7S2F/y+XKmGCv/kPZlaXwgQj"
    "CUATqT70TMDlYljgVJfLmXgWPgh8RwWENhXCCkjDHG8rb9uV4XlDxfNvyKHaRhA4BSgwbgZ+PFQBgHAFiDb8ZNNv5KktT49PJV8m"
    "F31gpDKmDJUlYZioZNmMKXX5C1eo69OTOYMCVmV0cjArDGdnBcMRBhKSW1hOVGqORDXMyR26dR2CSoGV8BfgTRUO3udYW/wdaoGo"
    "meYA6rkUT13Im+nKHA/w+JT3JQkDJkSSpf4Mwpwyv2SQxMxpxBggz89WuwJkxZyClCWlPicXrG4MJi40lDDBa2yEROHnmWoh915K"
    "XrqWaAJ3j1/ENC1UdFOlLP8t/g7+GPjwjC09nPz+qiPzbQomQqnhUGQm0vBJOO/oNQjzhByPxRTeN3Rd5ZqfL/67l2JlWZx9k7wE"
    "foJ8nOYH2g6WwXxMxKyLcErYzgp0qahb8I1IUlMnVg4yWSCYMLy/JaE+TrWshTnI6eHAj3gLfbXCw1siCLLwnKNwVisqEIWn5ErT"
    "Ka2CRY4LyeH91y2CxHUnlbmiWK1WQ3MCPqJk1A1594Y1erzuJIpU6QFiboWzomZYvZTUU1/EITWkKWa/5ZLWVKgnUAlmMNsVnMT4"
    "r9UHx2c2OWvrXJQbIgcxoC4UsPhRPJ+CIs6n0fKE9B7hLxMfEZ4/qy54fywrkuLh/lvVgpAdpnUp4YANYDgtQORSfmHFOrIgfQls"
    "qK5A0IWJrjuQiFC3SMpOmeBdzqlNedNmWurbhv8Xsuixl/rOqmW+3FriGdS0yfwf9H9JEOYMdkmRK7K8PMdbhmicwtiL4y/rlrLO"
    "2x/6UWzX9XAthks+9JUSGw4bOUgTOlpEljLDaEgnQaokKbGGI4Y0Qi82LFtIrC0lXryJJYtYdbdyUtDbv1ArPD/VCvw2SRqEZUsC"
    "TJXmmwlJ+wjCqYUPCyIVssxEwwYF+XZWtRTwMsvSkXaksWsF3NY4Uq0XuwuPjH0tHoTO1SAnQAJAENKCr8frBDQLrysZJ3pI+CMm"
    "6VoB4XSoSjAnxcR8tS7wtv/KOpVNDMqQMSFAqMGRN23JqInZIXlARAHmMBQJXvK56VJ8g2hDBYosNTQ4rsBz2ZflIsyxd1KgLt+2"
    "Ddce266/wDdR8uCPWNpH4Mh6Dl5x8gUgkJ40EpAVZ79XjCYQv87n09hiJr7paZCkikkUbE8b/TX04CiwF07B30UfnsibgFeaFSSt"
    "UhtB4EN5TFhlwDugnyelhuEGWHVBA+A6iHN5Bby8d7jMiP1anoevGwCLeaKRv6qAQ1N+C+Fn4Qkl7GgkFOnazRBWHsfy68ir1m3B"
    "lB2p+qZ0XC/4K/LQEF/fd4q+ZOQTWhM+4KJh+ZAUfs2oMYbVmotVYME5YUgHnwlDsFkDgZSvgQccGD5v35Z7Tbc+YXepDjbF9DzP"
    "DnzfN0H9CFe6gjtW4oAnAAZlwT/TqSrbHEo+h+U5shRhLuJgQRgKjfn4v8A5+iAe1AWps0PnQphoOiVIH4I5/A+ALKdbDE4SFfgi"
    "/oHGrNKRg7dhGyPPcQMH+uni1ovzqrpo2LjWP1/dtqUJeKSmSSRcwwgQsOFZGlnZbFjdCaWdZ2lByDpFNKoZw2gROvKWXrL0UpsI"
    "ZyXJ41/jGIIjYkBzY+VSYSAhEb1TdSQKSbQFAXyQNAIuFKbQMV13wWdvQLrNkYv7Ly/Ak542T09Pl28ufPJpo5wj/Eg6wk+PDJgL"
    "CJDjZAU4iDKSEDVWctjrRvexJIXopdzZkMH1ZRIxmoFKUBbcv0AfxggXumLG5wsMNlIIUB1HkTBEeCl8OTlVIJyQ3pBMNmwrcfyF"
    "ITXTkR3AxiEWwi0+tXLHP95cjz9+DFhsGD3DmpruaMGO3wUkwneyVb0hDNT4ZcROD+lyCeX3SVqnWa0gXF1u4a1ZYpeq9UoL7H8r"
    "rKQnT7UV5CAKmRaQ1CdRIKONJvEQ2dM4LucnJyAGUiERCLQjzzs6MjR7pBIRWYP7f775x8eHV9fVw9XV1fBVQrHZrEZ0I9IDbo/H"
    "tkPjAJJaUCcShtxfY7qjShJX674tf/8fJjEb8afxHBxliS8CBR+u8s/2xeKXB4G2Yu4mgUUE4rjlTowABCMmIVRVIgR3UUzeLF0U"
    "mxYQjPzgRZrLc4sNAHi4utnes7r44TWuB/n45vrqCvAQjMunNhtRH56ZROAZ6Yq2AZgntMaMr0oJseGzm9Xv/1OQuxTMUuhsjRD2"
    "RhRS48+DgNgZclCBmYu26yqtpWQhElyYGO8qCSfwXTmtBOtiZopn+MIs+27WXf64xn3yusMfweDmdnsNYNzc3N4JQj+eLlzXsfco"
    "FZhUwHoPUJb8akSfmZSSh8fVFf9zVkuKRWeiJp6TrjK0BncM7D8Pwjg1sq6eiQbCCS6TGVEQu8C3YCHch50oxRbSTlAyqwymAA5h"
    "/IoAeFnz9INPm/d+TXkgGrcvrmsFxPXD9dXD5aaETTt6SSu9IEUoixieBD5M9FinXYJBbGgYS2bg1iUjynnMXlFLWn7qXmJK48+o"
    "Av5A/JqGBXcyYym5zpQsQCOsWFe0kD1qEu0xsmxWqZt6vuNrL93zKLWz6unHw93V3c4I3OO64z3f8ZIPiAtQAgiPl2LY7RfkWrMd"
    "sGpHyypFBsRNIJKBiyglJ7umWYSrmp7Gp5Ye5aqboW0yxzGM0Z9RBTfw06qV7hs8afYaSBaPKT9VLAYGemTBQpFNQ1fW1ATPfSUE"
    "qrHL9dKKknB1f7d/PUvB7lP3NzeQiB+Xm5XmmuMDrQdeYLowDfQTiiHPZhNwAlYuexLI5ZLJlWV4VkmNkGXgKoVw/kkQtLJXnReW"
    "zjQYgnqEdOTra7GOUYQY15Lsh1DZZqWZDAGMAyCYXnb+dImH/DMgXBGEHiDY2oEGdxv8W8tKBg2TJStyUEvwJXHX/RrQMEmJh1Ij"
    "pmfFDkyK1NH/9USTzWrjCjwILxPrOXv0pdwj2VWhZsouTLYJ0W4NMQgWztuuur8aBGPhmj6Eod1Iwd+aREsLDPG3ghi0Z5LxEFPB"
    "4CpkHAO3ttLSP5F7tRdaxhuVzHotmTB2U0EuwEYlIUbWZE0Qxy8jEGiWx1M7dd+q3qAOtAm4u9ufUofHH2ITDqkD+8c9nouR1ohQ"
    "6aQKngc1hTmcKc8p9S7GnXWX/XI5wjDGvp01tbCziOwYTIzmgZUW8oWNsAOAEE9Ygmo2Fcuhnme+cgpyMVEAEC4IwtXdB5cymPSX"
    "j1fiHexD5z1GcBrawknNrIA/Fs4yYWzZSt8HzCV9ebfeqIZB5uZYGq81hKbar/Qv2LafamXHaGy5ZOQs9XIJXhJBYa0aRogRa0N9"
    "kRmBOtX28v2auASEwMhaAeH+UxDoKh4ffmwqDYH1e4de8FnHdWAfK1bGY1Yxa+l/iljpaSSSYj42mejsFYdxLBFRBsavgaDBmjAe"
    "lH4bhC5lmVuqlTLPgXSvmmaWzP5uWAL0B2f2HgjaCozx+u4nJIEgPIAsNanru+81prF10A4ckPGa2dfjY0m8skEMRksSHQwyu1ya"
    "y6GxkxLeJgh+pRZh+GTLtAeQdUhWV36TpC8DgwZuQpc0FkurzF3AHATe2D6QO92BsHCMcnP5CJp48zMg3BCELoNRMN4HwQi81MlK"
    "lqeiySmTrBU0dCbkXlKgorG5tHQwxGizo1/yELbn14004ljSfVb9li8ly1xJLjkhTca/Va24zjTfO9Js90MQ0ubp8vH+Z0G4ehgs"
    "40cgeCSQRrluC7xRPVIVT/ZKIJLoKob5VS6iS0MGra5+oRUaTNt3SgakkS59hZuNmJ9IOtBZfbSSSLK6EivAM/q2Pz4au4bnOAfU"
    "wTV8w/eL/hLh016wcPuSNgsK20+BNyKCarKFJ1bm7WFSuIjANrzFAoah6DoqbiLts6ViC12xwvtGjL8Mi6aR1sew6AsjGOP6GRBc"
    "P3XAEMI8tGLVOkRJCJcIE9llI41XLDKwONZILdw1XdcLXM9wXiUPBQQDwSAj6T0QXtzxARDuru+vRBQCCaEOnKj1FvBFEIaFwxiv"
    "Z86JZIG0lUXh4n9K6EP7+7cZUFEpEBVQutpPRhGpnzb1THTJUr2DLYttCBSiQjrRpsn8RDr2iIHLFLlpBiO4LUc7IAlAyNdKmkUE"
    "0jfbkFEFUK/0YQfCw/2NBNNgoIvXINjiHBAS2c7CYALfXLUdozhWn6QiU+ez36jF5eysYjwhjRzssm5Se2H/FAiw5Mo7JtbcSlSX"
    "dZPP8iXzVUPBdTK1+Av7wk/hzH1X881sFTiB4xwEAWYWFkHum/d4zzTCFeLm6+ecCj8tMeSdiidvriEKVepC5F95XuqH742yVer4"
    "ziJYwJOtWnJbcEc4Lnz4DSy/hSCc5WIg2MqwpMIUfeksIK8/0azrOxlekhmJ+VS6znm15UyXtioh5NYSBvcM9sAPPDB5cxG4map8"
    "mUKQ9kEYuekIYfQlSAK4IG/8VuVSHlQi5erqTrIrCLARSd/c4Q9jyZtrpRAuohGolPacIhuNj5hYKPtC81O4Ucf2DaBQMOEXQ0lL"
    "WvSCpKFslIHAZyyadShE5vifggBhWfgSPy9BM9iSeprX4nFYCWILHptTQ6mYN5si9REz20HgacyeNRlzOLZr7kBgmWVEDKAMj1e8"
    "twfoxD3vGMz49fXw8Djk2R5UTP3jqS+gbr5p2s/tJyPXPvLctGBB0gEIBr7qUiMQOoVyQoauvGZkLbk/GIjwJIqt2ArjvK0Qi39q"
    "GW2DbVnMq8dznlOcgBNIRzE4Y9upzrKQ5Uj8GsgB0+EugzrEkM2mXSHO3Xu/CMJ82APBQDJrvLf7+/ur26sfQ1Z17/rxgxhc3d/T"
    "ftJeQBSe+vPsCBJ/5KmT1xLfuqlpwu41HZg1IuQRZC0dAQVQFz2Ww1JysmYjVGFTn0GqYxVrzgpSpk9sAg9zgd+yxKnq/WwlVcZG"
    "egikD4XpGraklqlNN+WYqYtY5rLGW+4KWAe4NdbVqMl+kMIetJvLy8driD00ngHikEl9kiK9OjrfD0l4fAlCcjNoBFFAVGK6LNos"
    "bOMIAb4N1TMRSEO/8MUC8SRT865vrnrme3ncZBmzq7SXlkGew2Avz0S6zSEhjRT4Pj7GESy0kh3Yx0ODxVyPVE6b7SGbDWNTVqKA"
    "AdtBSFlchYFkzJ/AGkZ4kQASACrje0aald2TPOR7ZQi2qeTuAtf33YV/sHHjacDhmnlIwCEJ1yLTTDcNAtdlCcKQ/BpMjEAEL0rT"
    "azv+qFgrQmDxXITUoujWZogqJxZ77qMoxgOl9HzGEQJbMuzRlK2YPLp7GjKFVkrBp2/E+sAogqxmJu7U5knAlBhA0x/5rlp1sBmc"
    "i39WZYsbgz2A1YMBFAiAQLu9/T0Y+K+2F4HAi9GT0HDKa1ZMX3PsDF83W1V4yUeoFwlVT8rujuwFzHO5qRFNWapvqJPuvjN23MZz"
    "aeCIeDwxpG0MPrSNTLHXDD+jE3bgsa3uVGfvENin9BSxvjUn+QIGqeOO/JEb4JfL+4ZBE2FAsCV9GKuC0FEMxCPSGhKCp/b5zi/6"
    "9vv3VzhAMUir7mhA1UteAjXV28EKHiwwfh3rFtdEoVuNUv8IsbrtIo6oQBEneL+lCEJ1lkfhCbumpZNOn0zhPGAbU+fDqpQHrlhY"
    "PKu5AyHW50ywh7PfZjoiJuvLMjrrWnJlzzBtM4UdfYK4w5xd399dDY+6h65DduSx/ri/FV+o9GUPgu9/XLSvQSAOa/mpK/pKoje8"
    "5Gb/JfF6d3Qjwqg0ieI9D256U6pi5aykV6dnDCdbEGAY5qdhVDLLZHzcjVEzV5LE0y0Ik5hHb9hItpTjutIfABubmtBQd0TSqngQ"
    "nZ+6VWX2noZimyIE16Le+1Jw/v3ij++HQAAMYhvwsG/uxGUOL7l1IrCYSl9UBqpKPWZfbGhnJnRBUsw1VJdcX38BgnDKyvc/aoa3"
    "6R6ZXdb1rztJmOpzSzqBpO6+DGdwDCasFCitBAXAgDd5Dd/2cHf/8LArptEUiNO/fpBn1nd7UnB+VuHZ9k9d2x2AQVkS0Eh4TLEM"
    "z9fVtn51D6Mx5OEQR5BVBaNV1zLWgwTItA4OqND3QJhYwqNoR4x38su2v0DQEEbsvhRJkIuduTLwQ+cRP4SkRQ8269uIkD3QNQYF"
    "MOasHUk0fCWlk6utGbjm8xrs2wsrWOR0D133wkfsYdTRr+InaRhAMm/vrgZeyQLN3Y1KUF5dKbNgwmu49J5asamE7CZfvyZLvO35"
    "5MWNABRr1tQsjRxpxuIQT+JrQIQEu9cgAIbjEyZa8xZxTSBnU+1UW22efvy4GoprBOF6qCGpsIAgiBnHWz1/cZer8z/EM35/76JO"
    "QJcIwt2uYkNmvZelvRMRg6dK08AEPfECeGtmmJcnsbSZ43pxI6cxHDwZky89Um8Zs7GgICThZPoRCLMaDAVxDezrCGSwpTI8vAHh"
    "egDhQSTiEQb+9d3+/hkI3y9IMK5uYHFvtwmX613BakhV3ylbU2UpxzItFp6TNV0OWViyYeItCHPp8KBV8A6WJ8c2g70iGuzpWxBO"
    "AUIyK8mWEdMQyUVWy9NSNPcVCM+5ojeqwDvMcwGh/f7B1QknYlQ1XG9AQLxJ74Hnwoh7IdmFdf0bqMJ02zr/4kZ0mdFRsFK9OJxQ"
    "8ukalkuON5k+g8AzzAKLHp/ynF6TLVIDgaPLChWDgrs7hcErEPicBnl96t88cIDAz7UfgvBdMcPr2we80lCxlfTbMwgs1CDQajOE"
    "MMaCJ3bdUs7jTrfXixvRQ7DnJIQoOHyKb/u3A2fFBHMk9Gr3o1+EZ8gxrSiW0FGTXigHFIXK8OMRb/H+ZTllL2kolmt9fkDY8wIo"
    "tBffP0Xh+gFB1wDxCxB2svYIP4koxfNMMEfEPizK8v5PXt4Jrq9fTyYnUVj2mbY4NAHOdA1yhGX4DgiTY8gYjG/mCwgwyBIyvC6n"
    "vAIBb/DpkA8EUTr7/fy8+wyFix4+4hqO8j0Q7pXC0VCl9giaDvbGWhmbXN+C8IUgUJ5LLdAO0MaFnXUluwz0d0DgaAt4BicYM3vv"
    "0pXQl1+/D8LD7dUhe7BF4XxV9P3hL56L57wYZOER3Og9EOST9JOZm3rBwnCdRSoeIo7j04MgTMEpEUEgjjqgDgwfk3AIog+AIKcZ"
    "CyfwqE6aS88ADEiW35WEe7EH71CB77CM3QEpuXhxNUzMIQZ9H4S7W/ofhtyLBdPQ3lHWsYEoig6CMJ1YeQRRsAP7tW1kA0HDg6nW"
    "fPIWBNAnNqrkG0TjLhseDMNllZl1Nem9uRvShHvXPaLGxx+Qgz/++ONdHN5+Wu78j91FQkUP9Hj9cH97c/u2ViG/iam4biV+Ww7v"
    "0jaymj7d9w7KOsqUhjBkXsF7UaPlz7rGqsvFvR4CYSLDker1ig0IHKBpS8zAfJHKGr8B4U6yAe2mfb6b759fF80eANuf7IVC39/f"
    "375TtLl6fBTKZLuS2PNNkgUetpm8AUGmNID4IowavSxNkjqNaRZ5duEQCNKumxRr8OXU1KSnbpFVQukkAXIQhHsqQ7e9le+HYHj9"
    "qYu3EBAF5g8QNT7cH65aXYsb7orUYycsNMKHbazAFU4PgoBQSNWj0heDSNgNpGU83WS9A0KihqOsfNccsT/TGHluWhKFe+GLB9Th"
    "5g6O4enFXb255/NsdfEZBLjEEwOD24MgDBH1ynRVS86R7btpw6NC08Mg6AkiRHhJ4/XwCc+AWYyi+VsQpnLmOUmsghk1fygPGl5g"
    "ZkBB+OL1zcNrEPjuIKKvb2sfBhi9oijbdvupdzH44w9VtXi4PYACQwuW7BDc20NsyL6CFUe3JBzidUASJM9G0/hKHRwfZjEMaUpe"
    "/thUwnA2QTQbZlK2o3UN1z9SjPGKrG1HY1UhiQEfBKE9INvqnvFXkWVNW6yy1bl86gMMlEIwXr/d724RAvVwreQAj3FLfgzbXQRN"
    "n0eWNT8+/vL2OiYITfMShIXtaFnHo+rvgWCFFITAdY0tCAi4bD+rBuN4+wIEsP1bmEV4x4N3xKtaZZqpFRUreGZ2/tIlHFaIh+H3"
    "PEvbA+FWwbThO+MdA8SbdCAKbD5+DwSwRlAe54UkeGNow1fEmZODIOgcerRmY9ZzTyF+o58KaSQK+yDcSn/u41tl2MHQrVLN8wMj"
    "a1Z2EAQmXqf7EIQLSeFdvexzuhcQfrBE47pQ02cabBw5ad0x92xND4BwOufpvLZ8OdvRd4y65oTQ6WEQ4twq+ipQA0eHmSqGJCCk"
    "wPZIdbjdk4R76MOeZ3grC5mXpq7jB+VF5iKsxeucfwgCFAJg37wEgeog1evSTAMY7GcQbMOlgyAIk0OCMDmxIlAFY/+AlJOCJBTz"
    "MH6VT/kyJBpPwjCpJROx39EDP+kHrtCFxys8+ueARhLPT1tBuLhou4tXXiINWKPxtX91hRl4PBn0CQh/8NdcCzt9BuFBMkvgivYi"
    "2BtVyQ89T7hCYkVvReH4FPYytEpQ58VzYgVROCmzNZlPDoIw5QC1JjUC52VjnuZ6QXrei3G8fngGgUkxGKvvW+Gv6+6FiWwrM3Bt"
    "KnFWswfBXzifgnAhabwXkoBfeSW9HKY9Hu3V7/HOxk6qaGMUvpUEFQlN4B/GwXM8bTtOXcOMxCeHQZhwuEcJLV68BGHkGoHnSunl"
    "ZouCgHB3Q/f4fXvLqVN1r0DwfMcZe9qqyoAGx3oXn4AgonD1QhJUhpHdqqoJ3th/PgGEu5lZYfz1MAinCfmSvdidnMQTaUs503AY"
    "hPmpJBb9/fYh1ae6sD3pzXsWBQHhZt8itJXr1/0LEM4BgmeMXW3VpIHjsLuj/AwEiMLjSxCEKW4qP7DfggDZMhDu6eHyHUk4DZOS"
    "1ZNd/OCOCjClZMijvQUh1gsYH/wy5yUI7BwwVUj9AgR5c7ub6ipNeyUJ55qHaGfMjOBKk4qm8SkIEAWG1M8g3EtjE2N79y0INku0"
    "mxr87z11CKEP0MXtuNeR55QNAsj5Hr3anXk/4egUNgePFgfajLWRYaQp2cKVUthrVRTYdw1ts1o1L0Eo2AwvPTFF5fuO5xjO5yBQ"
    "FPjaOyd0O/Q1ee6hAoJnkztbeRxPv75ViS8ggHnDBk97d+CNUXQ8//LlLQhfQ7YowCya7/RV2qyKXz6yIWkHwpYjkAO1G7natmsv"
    "9kDwR8zRHUEUnMXPgQBRgGm8evbE92IVXXthHqofQDJgyCbROyCcRnpY11yzsK07Za2MxDn5+haELxEcZ8nDpu+0FIooyEN62JmE"
    "rX+86JqmbeRq26bdigNJrn8k830zfgx98M8/BwG0EW5nj5PxUMQosMfuwS59sOCeo34Og6DHkU6jsB01YaucEhsZ3oIw5yiQhtH3"
    "OyCYJox8T/+1NQq3V5ebbjAHmZu6bob/4ir2QUgJAmLeOvUNgJBWzyA8fzRkoPa85P3V/TZAu0Vw0qTsWDLeab+iPoTvgGBxKCDb"
    "nhw1UtDTqibnvL/pKxCYsOU50LxvEKK9B4LrOcoqSOLnmjWjrVlsO5lAOlwvJYF1Cy+tShrGhfEMgqpPPc+XSLNsRzgQtF5dbznC"
    "rRwRCozRwYZlmMlgXHLGWYy7OQhCIkbBFea3MBBB5vExo8yXIJAxW0k0gW84+mASga0cxMPNze39nTrANIROF+1Ftxmuvt3RRtY+"
    "HNiuAC4yG6ceOHw6fPG73Dcv6X/E33Ko+vtWFOAfrqX5+eHm6pFlee/waT88rjG9N8etfD2ZHwgg5jxZ3/AUDQ93MFMmE4IPgjA/"
    "GU5Yuu+D4I7IFR6orvcPAGE/oYTQp+eh6P0ASUAYgeCPygqPQiRhACHzfNLQlEgMcOCvAMJwMeiDhO0PEjQ8lZn3PgiG47tNKyAc"
    "CCC+xAgfyJzdbRm2z79G8TsgHOvf2iazPXf0PghCG5lVuLmV0uNe/Hixeeqbtu/3Q8qWVTDTZtPbykhNLkNQIFz8kfly+yIL+Msb"
    "RCEQlbig6RFJeIBE0CyagfMRCHa5KcLoeH4AhGlsTaycAdG2Z4+T874cBiFeMoB0A8/+4KSQ6AMLYlCIVyDw/gFC9/QSBBkMMMqg"
    "Da5PELKtJKQpBywQguDlXpyVMgo3WxCk+Ob67vvqsPBHq3VlRaeHQkk9nutfhS5Jg45nVGRWpy9AUN9IEKKkXJOR2O8fnFtAHzp5"
    "SLfU2cenPZLMCQHsQ+jbfRBMzza1xSiAXUx90wYcOxCyQQjSl8uBcH3/zvhBGMI1Q7RN+cGpEDkxZrACES+TmHXIVzzhVD89Rfgg"
    "iZUFT4CWUSwzgw+BMA3rjgNxR++3AoPypXLC6eb26vbh/nGPLl5wtw8YQtvugXBxjvjZNLSFVvB4C0DQsq06bEEQt/D6krrfzYOA"
    "ICcnEdK9D8LY8Xw4STY3vr03PvMYljHjyTVY/awtBrt4CISTvG1STfug34tDGiXd+HB7i7cIq71nEjouvMGfiz3LeEGPC1PgG1kD"
    "IXMXeyC4gz04IAlZWmxaeGI2bdzL0ZjtifL3ZoQFo5JTPsN3QFiKZTR4cEAr5IDHO+qw1PNNRQJmfNQWDr4EfZBsCq32CxCIwmsQ"
    "ModnvEjTKtM3+SAUw/wYhGy1bpVlvKY2XGQIhD9YjwTL6BScThfG70gC4oEVW8eNlHYRrPD4MAg86FWwePkBCMxsiZMcQNhLsLZK"
    "GcCa+xcgiEWTuYZwUq7zGgR3QOElFq46UQcQxCRUqedpn4AAo5C8D8J0AMEJEELmcJAHXKnOwYhhvV5p9sdHim3zSA7F30mHZbt+"
    "vt/dtq9uL7kEEAym1+w0WyGW9tghvgUBNgEIBOn+tQNBPDFzCmISipHjmB+dgAYfz8AUoiWny+tv82ynVt6WvDffdqqKza8nh0EA"
    "t4TefAqCnAd/uGXz2n4YDcrYbnr5s6cPFzSHnhnYsHRVxmlC2mqAKOPgHfcFBKm/hYIps0vJKQzniD8Hwa86zut7B4SY2aWxoTle"
    "yqzSeyAsLdpFY/wZCMHofHPJLsuHF7mEi+ZCyUL3AoTK4dQpz/ZXRTYKwOwAwuAiAz87X23v+5U8pEJHJLFCu7jSFs6Ho3lHjm/K"
    "8U7rMAhflmHVpnjCUEsY0CTUv74HQl+x6e9jEOAeCp57ZGHwctO+qKxfNF3L/t09EM6dAKTZ4JIY038FQpqedytzR5r3VeIZBDqH"
    "JjPdjyUBIGgrHmF8B4SvYViu2a3Bs/H5xNLnB0CY6PMloyfH/+zMkOmNGEPdKhD2TAIk4VxaNts9SWil1cP3HCiFiyDQx3ttdiC4"
    "K/A40YlnGAYXyWO2MDxbEGzHcD4EAWw4kwF1TLIfBmHD6IHODaRZjw/UqyxrEk147P7zGT2u5BTuGUjvgSC6cA4xuICbeBaQllNO"
    "Up62ErvuuFueILQ5W12sTETStrkDYWsZFQhCEy6fKtcxPj7PJMV2BJKTiAmjAx1M8P9s4SII7XsgTLmTpuqzz0EQyJ9+3F3dvAKB"
    "hZeGWba+2eUZLy7Y/IVbHMpgjrjIAQS4yNVFMcrOq5X5GoNstAWBeZvK9D4FwdDShrd3GIRpJERhoUn4dDo5CMLxqZWEqsfpMxA8"
    "aWG6Ap17CcL3Cx7SbBBLV+fbHONF5XOWWVkOkoAodC+AQhxZFUfpqi3NrT7sQDD3QSi1nwHBrjfvgnAMEJjgYb8WYox3QNA5/xL0"
    "7lMQ7ICHodX0nD0Q2uY7jQGoEmTiGYRz9wiBT10MdT1YBy8dcoyZSiTAUV6UZpq+CwIrkJpvfHa8z+Cx1HdB+MpTbqUYxprZyNOv"
    "h/IOUZzQQ9qfTuI4so1FI9H0CxBgENqL7w0M4/e2Od9axvbctM2RX62GYduGaS+27oFhk0omXRTms2ncsiUYHhrGm7srNX1H+4gx"
    "atJkB8I7RWA0fQvCVxbbQRR8gsDB48eHQDiJLCvv6p8AAe9FgSCkvtnjiz1AgF2QSGqwjF0BELS02hpcDoRQIFz88ZxYhLzsEkwv"
    "JeFXQKDrLqfxQRC+CAg1vsdxOFzxHRB4ar6vnPHPgiDHXfd4AoziRknCHw044xA+dKuRbSgQjgYQ7J0kqFSKabqrwn0TQu1AUJMF"
    "/J8BYYUQKh6WEb0BIcrrhtEh+3TeB4Fn6Bzv5yXhBVm6aIvzTa+ih037/fs2B427N8ejCnHZDgQjqwSFlWJFGZPNb8NIAQE0QXzQ"
    "z4KwrqLYmh8GIWGXAqPIpiQIBzAAWVqGoJ3GT4wieQeE7+cIHJhjhG38/kc/NKkWNAMaQAiOKAwspdtOVrBl57tk2tOq66oDIIwG"
    "EK5/GoQFQeDk0EMgnEYRE84waQBBX8ZzdU5IlpNNt5VZbnaVQPoXQLjfA4ERQ//Hd2YTvsM9wFteFKuL7gmSMAIIJc+fcImQdNS6"
    "jupWYdI9lZPXByShUCDc3f+UTVCue12rmZmTF5fc7iTWGTxo8O+vQeCBJ/m+iYCw+iUQ9gMo6EHf/fH9QkB46tumhyZQ0k0DclpW"
    "LMUO0wbGdhA4qwtVejB5/PziAAhuqUB4+EUQ4ndAiOPwAAiWFVtRFE9egfBLNuHHFoSLzfkfzKWQNgME/MEHGTyCqeS0YUugtgiG"
    "KrLnnO8KMBebjVKHl0CYfzkIkITsBQjQkiixvuhTPVIgWHo0+WUQHnaZpYv++/e2ZwTZIpjsCQJMpRGknEVsS2+CHWSpOojjpUfZ"
    "trH5+4ogmF72OsXGpMrNvw3C9PmoZCxFWQWCHByLOX9Z7eRgekGfnFinAwjG5xg4vgLh6rlBoyEIiB5Yd2BIDQpdAXjH50o520lh"
    "GSXTyuZ0RJLOahdn8vD4xdsUY8qjNvuSoB0Zn9N5gsCRygmUPJ7MOUNseWoJDHq0D8KAQSLbWRqer53qMUEQdQjMnwbh/rk54Y9u"
    "g1sHcZZ8Oyljy0+wojdaLOyFCxDslCDI4YGFs5MEZiY3XVu+AYEHENkG8YsgJALC5JQrfROmnjk7SQcIIFHVCxBOYhm/O2wvZD7l"
    "dLKVhJ8HQdThaWhOuLhoYQn+oDpQOegfOLXS8V3OPPARPCy0cguC47nVHghP3aYcvXUOTz8ebv6EJFAdYAAAwuyMB9+TWEnCYBOk"
    "Z0tA0BlTyZQ1zqdB2DDfgmD/AgjPlvGCjoEciS6SFBp4bErOe1i4Zso8SuZ5o1Jq82AKbH7aGpOOs6w3NeLql9e5nI4bQDj/RRD0"
    "Yxlv3PZrirrsuNXjV5JghUu1REOWmOTQhgGE4pckQU6h9EqxlUqcC22GYuCfrJyZLgeCcBKyy4C6GvmcUeWaHud0gy9dSNUKMGza"
    "lamCqdVwWujiSTUzCgjlz4CweLYJp9YwGUc2Bz1LAo/Qp01F7zCNEnyG0+tkGgvnFp1wrXEpwyp+AYT768EoUMMvJNvO/zQN7MJ5"
    "Dw7uLY58Py37ZuWys6HWXPadgTMEfpZxF0a/6dS1aYpV8dypIl1LD8ow/lD5hJ/Ic5AxynnZZKnmJclK7xK3e8KRO1WTLgQENm1N"
    "dYsD9zgtn2aBCehEdjvjl/05EFTsyHd+0Qhb4NG2KjUWtu2PIH+Zb3uBtqrlHP/IdTyT2YGsZbQhc975p31xKoytWyq99idAiLg4"
    "SIbzrWUqW3xsRaxG+o7mmACBo3TYtMBVhqIOba5bYQIPEeZ9aXzQoPEWhLv7h0cedEDMeKHKsF0DwwhR5gAZtkrZC89PsxEP+zO5"
    "lxn0945viNqXfd/tLk5UXBXn5+eyZxWO8/JXQfAZRSoQOLeVW8UEhFqBoDOAciSfQBDmnKvH8UQiMFW+XIbJaRRHeVct7F8B4Qog"
    "XJIZwTBI7PgHqw7466mvVxxj4RicPCwdhJKVU4EQ53xRaYABW1tgE4hZ1zdVW23r9BWnvCoX+fMgFCzJimFMdFm/KFN3lCSEbOPT"
    "HC0dQJgibJZparJNJudspuWpbklmyfkJdbAHEK7BFUQf6BzImuEhOgp1+1RkPFpiuDyqxXOcnNLuszrP/gCOx4Hx4DSnQQoABseT"
    "t22dHnlHpm1Kpe9hHwT702m77jMInK5dCwi97GCNTy2VVMEDYesaF2GDOnBNTVnVVaFWycyncSxT2/xPF6cc2ZqnQBhGZV3QLl60"
    "Uo8u4SjZv1WmfsBDaLAB47HsJxrj3v2m9P2AUzn4tOtNq1qc2k6WPiCYzOBJbe6oFAf5sKcO/scDYjgB3DVg2fWlkGU8ZG5833Sk"
    "AGDJ8xOVXgsAQskNjwThJJZ1JVyvlegE4URAANG1fwmEazIFxglV+XRxvrlwV7T3TdkVi6BsUs4lGgg/tchYQUVYYvddzUGYOBiD"
    "nsNGhCxwquXCGHtmpc4A3fw0CI5x5PgVE60c/8Dp72FBUe+qb2Ey4cIgnRVZJlrZsSQgcMEl/EGoL6NIba3geoCfSrm/BAFvEY+S"
    "DLnqztua9XFm0JtypHGKBXecDiDAOKTuihMHA2/keoFTbbodCr0CwfV4CpHFf2lT+TUQTJalE57o4e7hKOQ+JtnDGZ0MIDDl7qoK"
    "FEHAd37Vo3geRbqudricEoRejXL8eRBuOJN/0170BQ/UnNc+jF/WZhnkftVw//HC0IbQz3cCM+UU0sXIkxMwWxA29YqDkQkC7Yct"
    "Z38vH6+un71D8SkIpnGECK3Jl7K1mTYgWrKXn2tdqe+TUIovnirDTZOT+Sk7WJlTmp5MT+dqPNNkyQVc+G2fDa4beyNlGIfp9BwY"
    "AKOYpk3bVWlW4798Jlx324CiBf5wps52jBGsgemaPvcCjZ5BqEwnKzs12i+Astg0ixQEnrZ6uJLY4bNZ/fBDI9Yi1VyNGHfGPczh"
    "chlP1EiIUC82LMNJQVZfWnM5Yj6ZTvdyDqf6ZKlLQfYnQHAJwv21OhLI9FLD0WRFBVKUZkWZ4fdsNlAt8NRU0wJb2x1SODJs0w5A"
    "RtysbHeSkAaan8migEwz/VSdqnieJ/MzIODlZRS7OuAm13wytybb7MIAgiel+SJcHquk9KvEy0RnybJOnU9BsE3pIlFnAx+uefyn"
    "vShSjinU/HQERmgiMmC5GX/81YoTy7anC49sj03D/oq7w/odCB6CzZHAUMI4yjyn+30QVj8BgpQdwqU1OXhNQ5mpYYOosEkDYbP1"
    "FoS5zuFzbfv5RtKxx0axy+GA5BVNIyesBunQmMl+E8CwStO64irirkxdZRzZ4eH72ihbyRKjLVcECIbN045c9NL3ZVbyjOztHgjr"
    "z0FwPNtlFS60drur9e01Uaf8qibAayCOrSp4BMv68gYEfRLDUXzarkMQXGmlGUCQftPLntWToZyoOJ+pmVlbreB04SRG9BGcWMWJ"
    "iplsHR2ixx0ItmkufNESmJYnDvC634Lw44mnDz4BweXpF/i+PDkMghWGTUkz7TkkCmGkv+wE37b14vsqaJ/9qXeQzl5Y73sZxgu9"
    "4KmUlENbYfMQHW3lYSXD70t25OImDQdvIV3RAvZborgDYSSxsB8ECKtqTpgZhtjiF6gB35+DoLGllaHgm4FDtBLz47yVewN9L9gK"
    "rh8fBOGECbbycxBMsVyPDwKCHBgXT86dZtKLlXKuJCuLWlaw16LQRpz3DBOJ6Lnb7AVNL0GQpuF0QdfAszV7IDQ065+oAyfI17KB"
    "4SAIE53NzWzh86VLY/nqJOlzg/ck75rR5zwBJF0G4cg5tftbxJKc61BUTQ8X2XZNBVso7XkjbVHgVwMcLTVNGr7NLmY8AIKslgyk"
    "n/dBnXoZQLhIjZ8AoWAMGc0Pg7Br5nQMBnL6MIbyAAhW/hNGgSCs2qcdCDd3asgULEDVZKBMBVhSARhgJgO/6tJV0wOJFQd+druQ"
    "aQ+FfRB85R55/lhAuCcIIBKfLjZyjLSWvfXJYRAS5pppnRf+Ec/CRZF1GIQpVwasNNv4cJ8U7biwmavhKDe3Wv1oN6UJi+PytBeH"
    "tcIY0ET6IEwgjkUHdDb9y5t/DQIPOMI9chD8g9K127traNvjE0AwPwTBMAI769qzaBlab+dvTdmyrFIqmuxvq+okjg/08ImbSFiT"
    "HSGQ43mtd/ZNGCY4nzS6Xz3P/ZGZ9Cuzqilqtj/SsopJQ592oVo5MEUZ99dsWmUPd1D0AwhH5mg08haur2bAbmcL3Q7HxM9H721B"
    "VOyDR+zMVV+fhfHrHk0hA0w/500pXTiOLSFUsnwHBJDJvKtdNh5+AMKIo4OHGtl22MmVmhJ4DmLQnHNAvJkydS3nm1wNHxcu6FDR"
    "8cjkIUkgCKadpk4h0wm2lFzGeP1oe/a5fAJCYBRr2e/89SAIib499CF9mBzHeaCjVUBgKoJzUM2PQLDxOuo02POgKZnNu6kuzg33"
    "otL8wE3ZS67IA8OJQnJqxqp96xuUOrimaTqpWajJtbtJjPcP21bOTyRh4TlVn39dxvFhENjAL4xLs8cLUtkwPD4MAg+NqbT7xyDw"
    "zEIv7c3PE19kSiCX/VWVtghgx/zVppUOdo10FQTSCFIO+H4fBDUD9odMut1KwhVTV3XgfaYOC4OLsDnW+5UobEGYcqSIp9rcxn7D"
    "pTbHb9rhpbkJFCKHKfZt+8NFpAz41YyDXQAhXTVPmxIBcr0IfO6266vViDzazZq6UskCtvvDLvQ7nrQDIUjdYVTH82QCUbPhjLT9"
    "foctU3e2nHaARZh8nb6VhJiLNevaSO1th1fVcGDbYRAs2diNOMD4BAR18GM7YOXu9k4N+3jqC3gIkxB01crUsozd21rB6c4tT5hx"
    "gMBmjywOIGRj2x72ATwihN4zNg9yNNYMPmgzpitbeCbIbpLM35yQlZaVJJa0km/vOry4m/kgCF++gDgneLEj/zMQOD16GMd2/8JF"
    "dKviggfnSxa8CvxisgXEBGy59QOD3qJ9bR0Zhosc0M5c7wkCj0izw33k2x+CYHCbVydnwA+CoCfR13wzpEoEBJkvdBiEr6ccHdCV"
    "buoZn6gDZ56pIQI7EG6uJL/StG3LKe/0klUrvdsudwRzFrrn24LCK0m4yCAHq0ZGGJGGX2/FS42S8RmVfgCCYzMe2FScJncQhAgS"
    "zgJAoM5Ka2PfreswfEcS4B5UttX7VBLc0YqjgDhR4lomkeEBqtH8m3MuhNUK3HZKUYBVKEEhMzO1PRfBgWhE3233CgsInrKJdI6M"
    "Gjjb7BqkUa3EcaBG5oc2AaFJzW0H88n0yyEQkpyj+JzdTfkGTwBFcAUHmqBBG2OL/mHxmWGEE2Q/zQ8Z9SCTyK63dmFTpkfjrOpK"
    "UISqhvP3R6DTcmAtWCxYjssqlhx6FUD0UIfUKxQGN9fDOphrGRIuY1Qc1/5kX7QXjNRYRplU/BYEWEYxCbsCjjR5T5bvg6DnfZON"
    "Fp9Iguf5wTB9ihtdBhDkqM4lN/02NW47HZVNSjtQbFpEVdwbxH0QALAUDt0qUUC8Xaop3jc3gzmQhav3P+qnzTniyo8fieYZfCBl"
    "os63HQAhVNFTsJ2fIEah1N8HgZOZNqux/xkIgZ0Oaz2ub2+2INyC6j3SMICdjYJA+hK0IPOzoixrjlnymWq0uQmz6iWiZOGpbypy"
    "pCtuixrmMlyrxQCdbBiRnYwftCt5gakm8XEtwWEQVDFh9wpHjt3U0XLb+/p24ha51SfLIXAnpuyUExSuZNg2QICJpMsUV1llR0cB"
    "rR1sHqgz4662cWUpkW2PXO4KluXYUoJ7UlPdWNgTEAQCLgaAZnmet+CpF9t+d2W0JHlqcJzoHRBiDi5GXLgTb1vms86jSTSZvjkm"
    "w0kSLFe12Xh/7+SRfaQCS2M4nx0gXFnZPmcibLb7W66v4S7VTD6+fThJ07QLcQ/MQEvmNVCZExDSgHuNqqZ/UrsuHn8M09vv7x/g"
    "Zx7u1BjsMuNCC27DMV21S3EEKI6OpEBjDHRxDJZeb8CD9ejtHR3HJyesu3Sltu/xUoc5Ba7QfjOFTw2lzEmdR/6eQtgj2/NlBJsk"
    "jBlJpm0dcFcPc2GPP6SnUUbw3z/cqT0n3AOSaUUDXeBaCJDGlT/k3rk/Z+QG3OdS9MMSB6B4S8/AvOr9sGy6L1ODMyGDUVGmrr9Q"
    "xazReDRyfNdwtwPyxsERAsg8DCfJgWMcHEUeRsMR4V2aFJrKhv8oOgzCF+6IbGEa90ZuiUd0uEZddtXZzKqA4bge43/ZSwNXec9g"
    "R8Zu8y5kWUV7fnHuIi5aSLPQCCAEYuMc1/cRaA7bTNQeiwcO6Jaw4f5erfxoGXlCAjjAbyPnJdRQJdPnPhsEp9sZga5TrskWv1gH"
    "vP5XgJBHdf0iVTQ+8sfwD3M9sfSDksDhMtVLum56abbyjYW/4OpGx8MdVPBdI27c8IKied5hM2wSvxo2vjyxnJKSOrIu46d2wOe5"
    "4FEgI1udb38QN84927I7SvavX8omINdLR1ApmFcYSNNcLBQI4B2Ab7e00nC0fzHDalknB4Ljr8cTti91xZH38sC3I42tkwMTt4aB"
    "U0newSq4e5nc7AI6bhg+JwR58PTFU/0ky9e8NJWiidi2xx/b/V+ymULdTFuXqywrIFyauZsESHvQCQRqQYx42WHDxSUXv9RFxlDD"
    "HJlQvap/omh6RxAjx2d01jZp4G23kSNsKPUYKEwPjSIkAWRbqfv6PC3XW4TS4vwWhFOeDKiYYNr5Z1ml8FRDx2HQjqDM/2q4mWmF"
    "f/m+wyw5Hupm2O30uBUGtc9HtsIABw5FV6fhi6KsmycF24/dxrTnTSe4AAHndPFyXCfr8dnVKPV84B84xgr0oXGlqmWbnmNwxFIS"
    "J/MDk0S+6ogf47ypnRdxqCyVhz5YofUeCDLKkif+tyDAsa9wi3xvDhQyGJUwhj+eKj/1XNeBhh+Z0oo2bLlSWMh27ZtHpRZPvcqy"
    "yi6szfMOKA5qutqtDOP9U3KYqMbNAgKZy1SCnj+VRmC7CLjdVXl5WYu6ymxAO1Cj/dmFdBgEDqotnNR+KQmpkbFjTT8MwsmUW9Yl"
    "t7IFwQycrL4U97/yEAywe+AW/ywQDuBNwn9xghFkvqzUmKHtxi/ay6sfB9eiiWNVm13k7mXlT1NVUANWNLloTrIlQ9B+WZN6ulyO"
    "BQmqJdyXCXyukXV1HrEp79BMmTiKlrOqS1/WmQ1OR+Ryh+g9ECAMkVQlj7ZhFHdWlnzjeLdVZjuyNRoOoMm8wOVpdhO8jiGaq6S9"
    "qlt53t2lWl5ztb0eHyXW4LFStTRHLTzadE1VnnP5UypOJLBt6XKTzal+xTjtx1MBCXZXtSjRE8cpUBIc8AhO1RmmUB868xrG3ySV"
    "8FId2E626oZm10MgTNkVLVs+hm4pLgjO5LcThrKQwTJkM+dmmsLrc26sK5c6be742WpVlIPpG0iEmIrHh5292C4MU+u0nO0jwmXK"
    "nGBDG40MNj8qk/vEJoZKGRLOcqc2jEdHYG1rDpmK2Mf6lvp9mTOKXiMQfc03YdTZ1QkfeWq9M8EwnM/qHlbBHg+Ht2yNj18thROS"
    "yzTwJVcyeoHh7Ob6GgyQPHXwDZSw4Jx+yRpeSZaAxRpJmg0LxTpIf7Cdv+wudrvrVWYfahZ4VL0fRLxdFa3iFNCNzLSPuKCSO4x6"
    "LrM6EATIsFVugkYUrbnGoVJ+l08SEInDIOBnQ9Dx1JEkL1kK+zsuGTOLzeMuRKmK1KkPSJ+HGz8jIasfgcN5K8uuhmnUMkFL+YEn"
    "9iKkbIEPhBebe9uEtyCoeRVX1xzx9tRKEof7oJ4KDb5BZpWNuQcJIKjS+oHccThlrn3xJhaS0Ier8b68BwKrWVzwYASeisFxX7I/"
    "fivWMi6SjQkc9eh7mvH6sl0uKfIck8d7VLpkV6tRmgBW7bI7h+N7XfctCKMRANJYh7hWJRilWfwIDMV1DUiCK1k17tU9tORCQIh4"
    "8sl+mymDWfDVML5k/o46cJE9GZMRDOObNc+ElVYRAlj+9T0vxotcTOkYby8It+ewOcmFQZchv8M46vu7B7Ua0rBl8pyHuzfNQyC4"
    "KT3zEKVePYqJpTl94jw+Rlbuwq3g58ITXX8HhGl0oooub1tPxsYCprEIl5E1fRN4cSjhNI4j2sbKD3zDO5LoLUhLGcTIpV0E4Y53"
    "Q1XVAheh8eLVOCzbGJPL2Eeyb3VYjHAFWsBGLGafYPkZGZgmx56OnqeF794kHXOjFqbdcUEUQzMKwlOdeT6z7CkiK1bjpVXrgE2Y"
    "W9LI3mW2e3QgGWFA17kvM4zecmdVnj2dyzRzxC2ugGAcBSZtFHd93g8bgG7ExPOgEyf/vxqHtbspzwcvqYdM3IMyiZxFzm2ri12W"
    "YFtNew7g7dTOajmcv50Hy8iMEyVWI/6gITlb3MRSxnAfMozcb8e8WrA42Ka74IJ5ioL+Hggnk3DYiqaJR0awpKks+y6/fCNFecmE"
    "2oZmHwaBDBXRu9Rq7u9vECuzOmEGqen77ksFeAaBoud4qWprfV5I/SC/rzRlXaINWilbb0JR/rcggPuyoiZp40MlbZ5DSGEVouX7"
    "IFhSk6sQzvpqQjS0G7Tx8eb6eSPR1a0aq60hPn8PhKMxm0OGwoqaeV5qnkcPN3r17VsQ2O0nI0B/cKbV81B3qUcRcxATuHmfyhBP"
    "VFvGgYPB8Rcr5MwEjjA80I5mMxJcbXIZVPoeCIwmqzWXw6l3iPAtU4/mYVhvcHd9I/0ZNcIdFdQdkgTSv3RXZlTz2D13NNpfSr0H"
    "Ao8CLAhbLc3+w+4p/EJumhWuHgSmtliwctnmJ1JOOwjCNEp4qmMlE9kPgCBS6qjFL/r8nRq1lURW3sIspO7IPpIegGFZ4rVqI7mV"
    "nDCLRA1iPAiDd2hOnohuMEw1vXqU9Z++ORodKqeJFPi27wfSBvKDdnQYWcwtzTSpZeCnzsJHHMfOFIsFlAMR9MkXfWIxU9hW2kJ7"
    "v5bLwzJFlCTzQ2UYBYIsjKThs/0jyaYspDnjflgWrBLjtI5ttzLdd8612woFWyXoaRQ1cqN3QGBxaxHAH0s96up2uwvqlvsDCHdq"
    "pj6EEs63WldhePo+CFw7XXaZ8d5JCRHTxaJky5sVvdOyMVmGUIiSS+D9wGY6ZcGC4UBZmF/mhPWHO25HZD5QSwO1Nupg3Vim0VzK"
    "BlQORH9XEsBrUjsoura+VJ0KyjvcCAZwyPCrxCCwyw3zivoHIIDqMHR6r09Z6ThpY5SH8fSwJEzZrpBwgSpPcQkIropnrobFlveS"
    "ESH9u2zZsej7zjvlAc/wuAb5suaYUZcYvAPCaMGpldWmqS8VRZT9g3eyM1CkCD+8cFjP4Q74/CMQrEjtm3eMDyp4i8ARrhCfHMy9"
    "c/BSRFloNoWTBgg+DQcE0CwU8ZEs+4CByog0hc+xl45z+De6NkSB7V2pL5z4QDMUc3/eSIMq1MOLkiZeszCl9j+VPvwiN8LBKHLY"
    "nBqqeOC9T78e67L1R+P6849qKME46yq80oFlWmqgd8yd9nnerAuNKT3HPvL8gG1Fjyo4fnx8FAxU1kSEAfTRPlwtWjAFxNb39FBt"
    "URyDx1RKVj5RFVT6QhVlroZ1nFWaBnDZKbSSq4STUI/fNhko2s91yGw9+vREKU12l0d5/B4IQCGBKOQdy9rBeOzg3ae+X6qFrwP7"
    "k8IJk4l1/YS4kLmAwyCoXdB2YPrOYRA820SgATGolQgMAF/fbzHIYA8XeAM2XwhML7KswyBMIcLRF04uDz471bbgYS1Yl+U7ILBe"
    "GbKsXXSd9I/ZYxYh/YxZJp6ZFwx+iImQN1w/8WjwO1NEAYJbsX7gLt6RBMcmBxzE4ErGNf9Q+Wjxw1VqpCY36IC0yVI8JkMPg6An"
    "EIW8qX3/sx5le+Hz3HYxiaeHQZA13ZxAMCv6ZgX3TCLnseogsgAIHodHRoEVleCyLtc2R29BGMGgHK3KTDO8hXEIBNuRQ7Rtc6nS"
    "MLus/aPkUSgHwXhkOoEGpKqcMUPyPgghR61yc9hnkiCZhZqJZzxv/XR4teeVF8JGJ+RdUblmtBgEPOYLcRYU5K4frwYMKL2Pl21B"
    "s8AzHAbb345w7RU8jJGp/OX2bJiCh1aSjt93tcWq3S6sZx5a1kdQLoiB60GWXISWxMAK+b64yOlELRbfvevpxLKSZZ7kXeXYi087"
    "tSWolqk8kW7tBvi+BGFK+5iTLjQZ7IGnVkI5AVHg23tUi7W5A1rqyDQLmh14MOGLl75JCqhHxn7M/AwCiDUci7eqhjTU1a5P4ZEo"
    "sHPc9G24BX8kGCQJAeBJvunJ9A0IDB7pHo+8sfETIByxWJrLgfF3QPh6Es9JHcsecVK6AAhjqK7hMeF3uS2ecDnWjSyfV4VY1gsd"
    "x3l5x89C8OJTklHhZuBsVfVKDNjWezusBVQLy0vHhxgAKm7qq2S7OnQhAqnVrfgACAmDBg3qvvgZSQh4anYGROMDIEC9Tien3Esc"
    "wi5wxEHA8Be8yfcyMrrrYRm8RBIqpSydKiWzxySQtHZDzuB16mmYdWrbzBHxKESzheBmtyRQqrMqRAONdLw9OUjC/OzsW25BHU6n"
    "L0DgskedyhAs7IX9EyCwtJe1Fbs42ebxXIBRi1RPY4bkHEvCRFMvdgFayR9irP94L82nCoR7hpcDDE9tucqkficVdb6VEY8E4rFz"
    "uRhnP5um4eAftiBg0DMqCK7Z18xjLyodye17ahNYyrmO8AuV2DAuuZWJMPFxzMry6fO6kjDh4tM2G3vOJ30+Ow8xtukhWNSd70mB"
    "rLzQQaSgB1XOA8UMS7u+cAK8GUQwadE91eIY7tlrttsUJy5d8vINcIBZcn1mkMBdx1CP0VgS6dztxi1xrNg4rFxVrarQcw/e7S5l"
    "I0dP1cZuYgChXbXrapbIafeylbkAORUjWsbH6hAgh2jkEvGsPqUI+91HsDc1KGhoTb58fQFCbEXUrY5DV5IcfjcpwHp5hoFhnLl6"
    "ehLhvbtmp9E+CPdDZUVwSJW8gXEyqWzLfwOPZAHS4abZigg8FyeeN1cLCPfK2paZCciAQV/OQrq/vOKgEI4K4anoBIKxBeEU/I7K"
    "YPvOz4KAoA02V20KeQMC7U7RbTiAh+lIJlmadZWNYajZOiAlsWGUxMPdHghUkCslDk+qwJS+fUNSsTtXBXopWl5JKWMPhOtr9TqX"
    "T0XgQbEgfF2RsOzIZM960/Wb8jfgIY4imQ8gCL2rGf97458WBYOrs1fcKau/BgE3zTFEHLzKah9bWPJKzvLiYabgbyrn+CD5hbs9"
    "EIbahDAdhURVFkWx2l1Sr2ykhv2oarJE4eaei2RU5u6eqdXrG7qGmpbIN2ES21wnWWZku+6qoiz/53eZfgDpiKKtOkQyatZ5uTn3"
    "U8Y04mHPPtejmCfJ5nMGYac6gsilXrRrznZYr9uCcpfnLMlwbQXeFHW9kFVxd1SKhzs8ueFUFD5zpcLLH1eqIs2ya6/2HnRSnX96"
    "Gvp0tlHoI/Px10NHL2Ti+krR5ieeI0rdEcIFxM4Jt2FbnBRSnX07Oytbzs/pSgjqKacmRKfxnIedCyaHf14dhnOVPG8OSYt0Xa1Q"
    "lCbnEFF03683bSu/iI6SNqdblyli6zFP/6sq8dDEx97eG4Bwe3U3aAPDzaH8/lydFw5Y11KdvxYHyP4FJtNuZH7I3f2VBOkSj7QF"
    "+GngpDxi+Q1U+TjCs4EgtKv/OSs5Q0imLxR5KKwmmYc5DEINUmfb9i+BYPiezH2Wc8aWOlIXcjRLI0NX6t9hHNdQR3qIZRJ+kyOf"
    "I9q6VEulb4sPUVkD9h493N5Iy8laxkWp3WmPSuy3+TgFySNrOZfSzCDdnOwCZCoNEqUqO1QFP/V4fqgr4RaiGAEDBwP1fVXW9A5q"
    "dEyTT2UZLDh+mNdNtnDGhmH8EggLRwu4jDZPlpYlIExDNXMFYrCpz2YzOMc1a34TamT4rQL2qbYIDHg7V2UDpTWbINAsqIwbZJaH"
    "JxEDIATks75UZ/2UxdwoOeFp8KfLodYNURBJgLsRp8ADA9KcQlVgDiyiaQoBQreWtgbqAsem9ByNMdF5UoH7/X7eO+4RJum6ZtML"
    "Fc5S60MTGcyC1y9+X85+bwB4BXKdQBKiaAZ7Wa008H1XjsGq5mxicM0O3+sHYfz0fEIkmGZ/Qpz99KRAuLzsu8tdrIiv/dgH4VbW"
    "L/KbIG8uHGNWitZHy5xWiZyFw8LYIg/LUBQV3iMHIsjxJdViE/jjX0eB69ICHz8O1pGwyZMWoRZhg6gVsxnsACf14I3wPVDmKAyZ"
    "uQikH3FVqua1wTdcK8YvIMDU8fBK39Y/6l4KCfeSkxyUQyShF0nopThzvW3geGpWhsEtABSD4hvNEX9tA52PcjU6b92U32bffofS"
    "cj7IFyorR/IbDHa1P3EZRuDZFc9RI4iYsvOvIhdZ05C3VQXp65ngJmNPdEaxuYx8gIFMyWKcValCYPL+K7VdlzIvg1zvCQLsIEH4"
    "cXt1KzxKmQTiddn30oEjy36utpnbhv1rqetktAb0Crw4GqrJBYy2AwM5myX5rJABOtQUDsrpK8fjAvo/dcE4+mnd0AUwCiMb6ckP"
    "zmkWFDuDnMxKjm9cssmPwrDmCRdQQfBHc6U61ZUhZNbpspczzzf3cnQDj/mJyg+BZ1RIhyCLxNnp8aT0QZkIFY8X2cgPfC2A3tVK"
    "BRATgSlDQWGgYbNxffv2DV86g6byvEccyoCpJpV1fH8OBBgGNj2TG1oEoeZour7M4RE3T3RDog15u66L3LIUfSxqhs0jg10WqRas"
    "ho6iQSvE4N1LyzYAeJIWNUoCCdDlpYgDc0b3gsngHlQfLCBwnNRnYLkhQYFJZL63FuUsOUyUwT+iyAYsDO67J0+Y6zH8VpP5vub/"
    "GUEQ3MaLMVyEkPFEBG5Dc7RcQu5loB95gugIPsugAgoYzvguy385ZHR+qnk7pXiASyQIjyTC0szBzAjs5xUk4WpgDoPksDIHT/w0"
    "JK15UEhDmKbRGCh2wtwBxUDGCs74/uAqOZ9+zRl6PQ/GSpYJbPlfnPBna/afFQUCgYCymlHWIXAV3kFEL5GXTVMXM0m4Cm+AAiJa"
    "jZZLYA9BYS6JqTfJChAG1cxJ+X5QmUIgUtd12wsI1I7LbQMYt4PK07+8rCkNCMFTzQ5csKOKt/xbnqj3UHNcHmx0nhd87rRaNYdq"
    "ykOhzWSGnfsb7LH2b16BxgPH9MhLjmpi0JpI0l1MEwkkoyl8VbIadBYhqCuVwjccWEhbtba2275WSAHz5azCCgZcEXzLfwqVBhSq"
    "m3Ho5+2kkxMiNcqgaV11xo4s/BorF3rcQSGX/LDioiOAQLLQQz8s+CwJqlZqLea/d43tlAdNuS4Ld6/jPhP8AhZ6JhzUV65lxOOM"
    "jCkRWCI47zwXGPAENYT8/kizs1VZb2ODrcCLIVTHxvb+qf51qYIsWAJmYQhBwzvGA+c7SaywpKNaV2cwA2AF66f8SyJpxLKqRF9Y"
    "ZmAXgcOTQv8uCNxxqpXrUj14oA0TyZFNS+bdw0LaVOtvVNGwqCiVyyXLEiEUZgOLmZkaj7kgkDfSFZu4n7YdvANL/vGwa+XffkUQ"
    "aJuygCwZKfubeDqKDx2vDnmMdIS3pUwma85+Y0C37mvBBoQmol4sdb456bVLxSD8uxcot0wrghwuObVpjnjKOpmcJkk8VQyyL74t"
    "VYGyZ8uUTi9BOwriRnEADg4TRjzZAYEo63bb880sMk3F416rM+WhqUtp6HR8gBfIxJGaI3bF9ELoydBmpIjrTQ3OtoZhEPqcRBP8"
    "fx4en5ySR1UcKvrvA6Ay8GBNoI7VjA9iPpcAfX6izDOddN/DOOl4V7QOHM8ithtvefabiANzSdzT5isg3DQrigGKp62bVDeP269K"
    "Sbiw3Q9W1UxXRQ0kq4ImKE7YRfgNBqbI4QhqSoDwlerbbDnLi4LWkYGOPAiWzhep99eAwBNFCx/WUdJW8+0VkSm28i42m6caLI15"
    "BoIgJRAEFLASFsWhIcEsMh5/MzhSxeQ5D4MrHAqiMVwqwSLfhW+jV3EhNqS/UDLJFIG+QxbhoWSudMiBqyRsHYhymMyg/+xaiy3r"
    "RCzXrJKSsfaXgWCMOftM9C6KY5lXeWpFFnnDpleRW1PW8o4K5rZyGgdqMKNs4tCyaR0iDjI5cgLJph56cxx+wYZ7mFMAID9FGSDc"
    "UlaBOugFXELXFWG+TEqRhLb4Db+soJdi4hOSoFvgibVs6/Wdvw4ENkk6q47pBR4WkAFuoTLQfUlfRcVUQ3AZSyHEq+mp5xAGsRbk"
    "FXLCo6Ksb1fyQsuEUUkvvGrHMJlnFY/a09MRgUhfLjkyVHgy/eFabldlVnuhbzliZbwFPCU8GmvKYK7ppIv9V3NJnw5X01Y8WwUL"
    "hF9knSzV1Nd18/uMEipDJBnhR0s1IXpT4VvpKBKJ9YTRVOLaG2YXV6t/ZVnqu2oZ8Eitd1lBO+T+120DEfhtprghc6YzmIKCtnmW"
    "c3k9z77yLJcKZigG+BmwmQRGIeT3tD9ReP11Em27PpcvFnImAijE8hzgGWbCHxnLr9kkEcM5cvRzi6CGHX+RtUxkBOKUGwPOePhD"
    "TvswuwjWWddVzatp8Ok1Twm39A35TEjRkqZA0ukFaBB0YzbEcUxksCbMcL5vxTgwgCF9AW4FJ1+mjvYXg8DOR8QRAdtFrVAHCuBJ"
    "nRr6jrf7rYCIdnAg8oYbZh1qEnoZBUrOLawiXi71KXWDiWXcezNs05RligSkEi/AeE2P6WPIxEUUrELSZiL6rHpwzjotjgQu5IjM"
    "tIVDmkn6yjQe1vzLQdAMz2ZHyqaSMyWTKGYY1eYTQD9R2VcqC8hUwfeFIDsKT4AHDCK4Pg/nTWKxEJGM/IML+/btjNnh3fXtNz59"
    "TsklL2ZKCAASkkj5IQnkq+Lb/1QcvFzymesKcNjlgmpHQWCir3QWwdgw/mpRENttjxecXNRIsCLPHHKL38vKA01CSU4dDeGtOIeS"
    "eLDZQQrcfLYhjRyJH7t+3l78KlGIWEFFYA57WrOElogNFCCq1YqItLQKS0mfqEybKo7Oczl/7dljWzO0v+dypHG2CFWW+Zh/6zwF"
    "QVfJdQh4goVYSRJoqm9PS75kem46PZE6LieF82RixARExMCTPmTJD0LJ7xMvK5HojE6H2ZFoUvRK8DvSwxqisKlCFc6SnHNDap7z"
    "FYqO43f9saf9fZfhBEdZLdW/GKws0mkcmILmo8mTU9xapcJKzvCiEFNwBYTJ5BTii/AGknsChRLFYBIXVJ9dMUuBiBajLMttiMq0"
    "RXkirZOwOeuuV7sX1oPycVlXVTFslt5C+Km+/pcmLdV/FwAiCm6g+SX9dMjVB5aF91FSThFJJpZM8lqrKeEQC5mPz5FmoX7KyX+c"
    "7QjFgTsPvya5us5++41GJlwiOC5ZiMONrunuEjltxEeeq15iupyyEqVgaUES4dQZkLN4yHc06zI1U4NrHf4uEDiDZuw4HJHQtiz2"
    "LfkEQsluDJYi0ikIuPGcIFTCF3g7x6dyAAt4daxoSzUPDkFdJACMC4fUJbynwIiroNljn/FSJff64veq24hrFlHAL2GFeGmRUM9K"
    "eEbD9rhW5+9D4blqraUlxyEzPiCVgZ+AnSCts+AnWI4QQzVIcxir6g0CT7kTaHO0hEyQZMrCCfg3OjdR+x5eX6IimFN2Sw7eEMJU"
    "yI2f/c6Iit/X9dSzJduKLNJzPIoy5XTwsfbhUvi/0DyKfZR8UyxGiblPOMKolJsqmPOL8sGKx8OY5FNLFbDKRIHAoJPPlSozLF+A"
    "oV/9Xgj5kUyqBCQVzWfyTfK85bdZLvPYhZMumeGJBPCSJNHx7F+tN/47OTdfk04hmi/p9iNdpn/kXa5BlJZJHJXKV1pbEOITgYVV"
    "EQUCDH0hFVRyLiVEXQ76UKpsVcjaUb9R/COhVejWzYyVT4QrEp0sl9ZyLo1p9abMnDT4eDXWX6oO3GWWan7RdgVuKFkqH0+DL89X"
    "2qyTWNG5Sm2dkebiqWza6BhgKBCqXBVKcJ+RJGXAvL+d/V7JB3xJfHGjXk+cEGSBtsKaIZCY6bj5L5YEJrQGtpP+BRnVX7CQtr2w"
    "mfaqQGVy6R2ETjOMZywFS6azNKceO+4FX+QhxSni4F4URNkEIgSuK9/WINiCL6A5OStKZQko7EqySqGCUTXsKbE4L0Znmn1b6+jK"
    "FPb6yHYM7X/7WmjGqu2pE5Jm1XVWP/KqKfSY7rDYenNYvUSP9eVgCOQsN50ltOCMaVJ+Wyjn0WEwOsbc0Aa6kJNELWWqQwEZ8SND"
    "94Q+CYRT3CIN4qbm0Pux9p+5vMDJYJBKSb/TLJD3wG+zF146BkjvVAUgmejLaCLktyIqumg7wup2I0kJuFQBYeslmUqfxOy/3Mga"
    "HlICutyuKRJuTed+gmUkHWtt4QODv98pvusrfUfLoJAlI1+m0yT1yAUSXB/BR8zMQHkGPkSGqSKAcgeCGqDxRLsoDpY0iWMjyBxw"
    "iwlHoypDwdQKREE2sTAWQ5TJqZICQcZQYWFo/ykQWLGV2XGSasXbY5AUhzxLq0ukTY1ecxwEqzPS5oL48kso7TUbiYHxp1XJ9DCX"
    "4mq5YoHFWuoJdCqW9VXrim2KEfujIsqBrrPrQIev7Fnp8n3bWNj/KRQMZ2yPPUdzOFqxUCrBIHB+MgF3KKpaNVfyP3JyV5S6LSKm"
    "JLh8bNNKijUX3iw7y8gxZnyhOJrP9dMYfnawLAi62HOekBvF0g9QctKnpu0O0Gr/uQv+MiV3UjBI7QXOEsYBzgIxngwRWfctq2QM"
    "qOj1ddj3aUVVYBpfD6fLJRNxYVKLtjCzfDo/masdlvCqXUvqzUgFGgdGJq5ngCBYaP+AiyPP/IUM+dkw+Q2FOOYOWpUtkNQi7H0t"
    "OY9Sikb5MR78pNqonVtxvOT8lznPZFQDqVYNiGoNBVuIc86aZ4Y3EV6mh9+qViBY+Atb0/4ZMHD5qc/WlIYpcl1yI7y7OFpOQWW+"
    "FawcDH23iCt0thLU9IcV7aglK6eYI63Uri4reV7BAGs405nSXDJ1nUjKFryA7QpawGV7/wwQeF5hwd5s32AVftNIPgX3zLlW3FYf"
    "nk71aWSxuapqWgRLLOSGtdDJhMtmTnn6cGnBlq5FXSw56KtAOI0ZJcU8uiw5VJ1JXbYrHAWeg1/8T5EEZZU4KSRwtBSPieIQTkLG"
    "mDyOhGCX2SMpW/OKrDk8CDsJAEJsTVXTMGzgPG8acYIn+nbZCOKOU30COWAeiunqum3rFXjBcPOG9g+65IixDA6XpgzWTULVTqKE"
    "OGFOkQl4Ps+TGK6UKZSSg5IHEI5jXUDiD+lbEKyY+KnSA8loKz0rmiz/+Oddu+htgZCC+0u41qKYhfpEKuZK73mmcslh0rHM/Zr9"
    "BknfgfD1hKfRh4hg2MfAFWVLZQh+Y1WKjR8akzqL8T8ThOGDI3shBw9TjthspJIYShklPp3IHh3iwOFnCVsNqC/TXRs9N3ax8cga"
    "DipMYglQZzNWMzspblMI7KOx/c8FgYf9xmBQC096xVJ6C7Bmyjgn4BKBY0i9bkWT+JTJVZIifOqU291hG6xJFM0RIsbHkpHX9ROd"
    "XIM1q0a6XjTQdNcfH40N7b/iMiTDAxzoEBrVXyCaTfcpwfeQhIiGj+KYflDqbixlzGasu3CMH0k3z5DB4jjaf9vF4VJ81z4nrrUt"
    "j7sU0miAAJAeQ9oC5SKrYK98pEYfMO/+7awoa9Yly4Ii4Di2zGH47wOB8zL8gJxatRs0PYutrDuogiNPNutKHlR5Sn1eDsBwljd7"
    "drju2PDT1Df+0+HBn+74sg0nAKX2A9mOIaX3iuXnjaCBq3y+8C/eO4uzTSVD+GhXeP8ckuHY2hEE4r9QHYa/jjh7xR6ahxw/G/p0"
    "eMf7+wxanolix042PPDxwhsfGQ7srfbfJwIfpSb3XJszrAgertR/aVXt/zs3fsBrwIEG0BB/8TIIto2A/W0+vv5Tx9r/qy81U2Mh"
    "+zIRdi18D0bDYzhOn+qpGbDG/3EQBoK9nQCvGVvrsT1D/n8fgn/m9f8A9m1Z+uZs7HkAAAAASUVORK5CYII="
)


def _logo_path():
    """Path to assets/cswd_logo.png (or cswd_logo.png) next to views.py, or
    None -- in which case the embedded logo is used."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "assets" / "cswd_logo.png", here / "cswd_logo.png"):
        if candidate.is_file():
            return str(candidate)
    return None


def _logo_source():
    """A fresh source for the CSWD logo: the file path if the file exists,
    otherwise a new in-memory copy of the embedded logo."""
    import base64
    return _logo_path() or io.BytesIO(base64.b64decode(_CSWD_LOGO_B64))


def _seal_source():
    """A fresh source for the City of Iligan seal (assets/city_seal.png if
    present, otherwise the embedded copy)."""
    import base64
    here = Path(__file__).resolve().parent
    for candidate in (here / "assets" / "city_seal.png", here / "city_seal.png"):
        if candidate.is_file():
            return str(candidate)
    return io.BytesIO(base64.b64decode(_CITY_SEAL_B64))


def _reader(source_fn):
    """An ImageReader for one of the sources above, or None if unreadable."""
    try:
        return ImageReader(source_fn())
    except Exception:
        return None


def _logo_reader():
    """An ImageReader for the CSWD logo, or None if it can't be read."""
    return _reader(_logo_source)


class _NumberedCanvas(rl_canvas.Canvas):
    """Adds the running header (pages 2+), the footer and 'Page x of y'."""
    footer_text = "GeoAid"
    header_text = ""
    show_logo = False

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self._saved = []

    def showPage(self):
        self._saved.append(dict(self.__dict__))
        self._startPage()

    def _running_header(self):
        top = A4[1] - 11 * mm
        x = 18 * mm
        readers = [_reader(_seal_source)]
        if self.show_logo:
            readers.append(_logo_reader())
        for reader in readers:
            if reader is not None:
                self.drawImage(reader, x, top - 7 * mm, 8 * mm, 8 * mm, mask="auto")
                x += 10 * mm
        self.setFont("Helvetica-Bold", 8.5)
        self.setFillColor(colors.black)
        self.drawString(x, top - 2 * mm, self.header_text)
        self.setStrokeColor(colors.black)
        self.setLineWidth(0.8)
        self.line(18 * mm, top - 9 * mm, A4[0] - 18 * mm, top - 9 * mm)

    def save(self):
        total = len(self._saved)
        for state in self._saved:
            self.__dict__.update(state)
            if self._pageNumber > 1:
                self._running_header()
            self.setLineWidth(0.5)
            self.setFont("Helvetica", 8)
            self.setFillColor(GREY)
            self.setStrokeColor(LINE)
            self.line(18 * mm, 14 * mm, A4[0] - 18 * mm, 14 * mm)
            self.drawString(18 * mm, 9.5 * mm, self.footer_text)
            self.drawRightString(A4[0] - 18 * mm, 9.5 * mm, f"Page {self._pageNumber} of {total}")
            super().showPage()
        super().save()


# Roles whose reports carry the CSWD logo (the City of Iligan seal is on all).
LOGO_ROLES = ("cswd",)


def _letterhead(role, title, ctx_name, scope, generated, disaster_name="", period=""):
    """Official letterhead + title block + document details, as flowables."""
    logo = _logo_reader() if role in LOGO_ROLES else None  # None for other roles

    if role == "cswd":
        office = "City Social Welfare and Development Office"
        system = "GeoAid Disaster Relief and Evacuation Management System"
    else:
        office = f"GeoAid | {ROLE_LABEL.get(role, 'Report')}"
        system = "Disaster Relief and Evacuation Management System"

    center = ParagraphStyle("lh", parent=_base, alignment=TA_CENTER, leading=13)
    lines = [
        Paragraph("Republic of the Philippines", ParagraphStyle("lh1", parent=center, fontSize=9, textColor=colors.black)),
        Paragraph("City of Iligan", ParagraphStyle("lh2", parent=center, fontSize=9, leading=12, textColor=colors.black)),
        Paragraph(f"<b>{escape(office.upper())}</b>", ParagraphStyle("lh3", parent=center, fontSize=12, leading=16, textColor=colors.black)),
        Paragraph(escape(system), ParagraphStyle("lh4", parent=center, fontSize=8, textColor=colors.black)),
    ]

    logo_w = 24 * mm

    def _img(source_fn, reader):
        """A logo flowable at logo_w wide, or "" if it can't be loaded."""
        if reader is None:
            return ""
        try:
            iw, ih = reader.getSize()
            return RLImage(source_fn(), width=logo_w, height=logo_w * ih / iw)
        except Exception:
            return ""

    seal = _img(_seal_source, _reader(_seal_source))
    cswd = _img(_logo_source, logo)  # `logo` is None for non-CSWD roles
    side = logo_w + 4 * mm
    head = Table([[seal, lines, cswd]], colWidths=[side, PAGE_W - 2 * side, side])
    head.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (0, 0), "LEFT"), ("ALIGN", (2, 0), (2, 0), "RIGHT"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0), ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
    ]))

    title_style = ParagraphStyle("rt", parent=_base, alignment=TA_CENTER, fontName="Helvetica-Bold",
                                 fontSize=14, leading=18, textColor=colors.black, spaceBefore=14, spaceAfter=0)
    scope_text = scope + (f"  |  Disaster: {disaster_name}" if disaster_name else "")
    if period:
        scope_text += f"  |  Period: {period}"
    ref_no = f"GA-{role.upper()}-{timezone.localdate():%Y%m%d}"

    label = ParagraphStyle("dl", parent=NOTE, fontName="Helvetica-Bold")
    details = Table([
        [Paragraph("Prepared for", label), _p(f"{ctx_name} ({ROLE_LABEL.get(role, role)})"),
         Paragraph("Report no.", label), _p(ref_no)],
        [Paragraph("Coverage", label), _p(scope_text),
         Paragraph("Date generated", label), _p(generated)],
    ], colWidths=[24 * mm, PAGE_W / 2 - 24 * mm, 30 * mm, PAGE_W / 2 - 30 * mm])
    details.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
        ("BACKGROUND", (0, 0), (-1, -1), colors.white),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
    ]))

    return [
        head,
        Spacer(1, 5),
        HRFlowable(width="100%", thickness=1.4, color=colors.black, spaceBefore=0, spaceAfter=1.5),
        HRFlowable(width="100%", thickness=0.5, color=colors.black, spaceBefore=0, spaceAfter=0),
        Paragraph(escape(title.upper()), title_style),
        Paragraph(f"For the period {escape(period)}" if period else f"As of {escape(generated)}",
                  ParagraphStyle("asof", parent=_base, alignment=TA_CENTER, fontSize=9, leading=12)),
        Spacer(1, 8),
        details,
    ] + ([Spacer(1, 3), _p("The period applies to registrations, relief releases, donations and attendance. "
                            "Storage, evacuation centers, routes and disaster listings show current status.", NOTE)]
         if period else []) + [Spacer(1, 8)]


def _signature_block(prepared_by, role):
    """Prepared-by / noted-by signature lines at the end of the report."""
    cap = ParagraphStyle("sg", parent=NOTE, alignment=TA_CENTER)
    nm = ParagraphStyle("sn", parent=_base, alignment=TA_CENTER, fontName="Helvetica-Bold")
    noted = "City Social Welfare and Development Officer" if role == "cswd" else "Authorized Officer"
    side, gap = PAGE_W * 0.4, PAGE_W * 0.2
    t = Table([
        [Paragraph("Prepared by:", NOTE), "", Paragraph("Noted / Approved by:", NOTE)],
        ["", "", ""],
        [Paragraph(escape(str(prepared_by)), nm), "", ""],
        [Paragraph(escape(ROLE_LABEL.get(role, "")), cap), "", Paragraph(escape(noted), cap)],
    ], colWidths=[side, gap, side], rowHeights=[None, 14 * mm, None, None])
    t.setStyle(TableStyle([
        ("LINEBELOW", (0, 1), (0, 1), 0.7, colors.black), ("LINEBELOW", (2, 1), (2, 1), 0.7, colors.black),
        ("LEFTPADDING", (0, 0), (-1, -1), 0), ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    return [Spacer(1, 16), KeepTogether([t])]


# ------------------------------------------------------------ data helpers
def _flags_for(household):
    flags = set()
    for m in household.family_members.all():
        if m.is_pwd:
            flags.add("PWD")
        if m.is_pregnant:
            flags.add("Pregnant")
        if m.is_elderly:
            flags.add("Elderly")
        if m.is_child_under5:
            flags.add("Child<5")
    return ", ".join(sorted(flags)) or "-"


def _vulnerability_counts(hh_qs):
    members = FamilyMember.objects.filter(household__in=hh_qs)
    return {
        "members": members.count(),
        "senior": members.filter(age__gte=60).count(),
        "pwd": members.filter(is_pwd=True).count(),
        "pregnant": members.filter(is_pregnant=True).count(),
        "child": members.filter(age__lt=5).count(),
    }


# --------------------------------------------------------------- sections
def sec_registration(hh_qs, incomplete_qs=None):
    hh_qs = _in_range(hh_qs, "created_at")
    if incomplete_qs is not None:
        incomplete_qs = _in_range(incomplete_qs, "created_at")
    c = {s: hh_qs.filter(status=s).count() for s in ("pending", "approved", "confirmed", "rejected")}
    out = [_kpis([("Total registered", sum(c.values())), ("Pending (Purok)", c["pending"]),
                  ("Awaiting Barangay", c["approved"]), ("Confirmed", c["confirmed"]),
                  ("Rejected", c["rejected"])])]
    if incomplete_qs is not None:
        out += [Spacer(1, 3), _p(f"Households that started but did not finish registration: {incomplete_qs.count()}", NOTE)]
    return _section("Household Registration Status", *out)


def sec_vulnerability(hh_qs):
    hh_qs = _in_range(hh_qs, "created_at")
    v = _vulnerability_counts(hh_qs)
    return _section(
        "Vulnerability Profile",
        _kpis([("Members", v["members"]), ("Senior 60+", v["senior"]), ("PWD", v["pwd"]),
               ("Pregnant", v["pregnant"]), ("Children <5", v["child"])]),
    )


def sec_households(hh_qs, title="Household List", limit=80):
    hh_qs = _in_range(hh_qs, "created_at")
    hh = list(hh_qs.prefetch_related("family_members").order_by("barangay", "purok", "full_name")[:limit + 1])
    more = len(hh) > limit
    rows = [[h.household_code, h.full_name, h.barangay or "-", h.purok or "-",
             h.family_members.count(), _flags_for(h), h.get_status_display()] for h in hh[:limit]]
    out = [_table(["Code", "Representative", "Barangay", "Purok", "Members", "Priority flags", "Status"],
                  rows, [.14, .18, .11, .12, .11, .17, .17], "No households.")]
    if more:
        out.append(_p(f"Showing the first {limit} households only.", NOTE))
    return _section(title, *out)


def sec_by_barangay(hh_qs):
    hh_qs = _in_range(hh_qs, "created_at")
    rows = []
    for b in Barangay.objects.order_by("barangay_name"):
        h = hh_qs.filter(barangay__iexact=b.barangay_name)
        n = h.count()
        if not n:
            continue
        v = _vulnerability_counts(h)
        rows.append([b.barangay_name, n, v["members"], v["senior"], v["pwd"], v["pregnant"], v["child"]])
    return _section("Households by Barangay",
                    _table(["Barangay", "Households", "Members", "Senior", "PWD", "Pregnant", "Child<5"],
                           rows, [.28, .16, .14, .11, .10, .11, .10], "No confirmed households yet."))


def _relief_qs(hh_qs, disaster_id=None):
    # Household-level (legacy) releases for these households, plus the
    # barangay-level releases for the barangays they belong to.
    barangays = list(hh_qs.values_list("barangay", flat=True).distinct())  # names
    qs = (
        ReliefDistribution.objects
        .filter(Q(household__in=hh_qs) | Q(household__isnull=True, barangay__barangay_name__in=barangays))
        .select_related("household", "disaster_type", "barangay")
    )
    if disaster_id:
        qs = qs.filter(disaster_type_id=disaster_id)
    return _in_range(qs, "distribution_date")


def sec_relief(hh_qs, disaster_id=None, title="Relief Distribution", recent=25):
    all_qs = _relief_qs(hh_qs, disaster_id)
    # Totals use the barangay batches + legacy direct releases; the goods
    # barangays hand to households are part of those batches.
    qs = all_qs.filter(Q(household__isnull=True) | Q(barangay__isnull=True))
    live = qs.exclude(claim_status="cancelled")
    total = live.aggregate(t=Sum("quantity_given"))["t"] or 0
    claimed = live.filter(claim_status="claimed").aggregate(t=Sum("quantity_given"))["t"] or 0
    kp = _kpis([("Releases", live.count()), ("Quantity released", total),
                ("Quantity claimed", claimed),
                ("Barangays served", live.filter(barangay__isnull=False).values("barangay").distinct().count()),
                ("Households given relief", all_qs.exclude(claim_status="cancelled")
                 .filter(household__isnull=False).values("household").distinct().count())])
    by_status = [[dict(ReliefDistribution.CLAIM_STATUS_CHOICES).get(r["claim_status"], r["claim_status"]),
                  r["n"], r["q"] or 0]
                 for r in qs.values("claim_status").annotate(n=Count("id"), q=Sum("quantity_given")).order_by("claim_status")]
    by_goods = [[(r["goods_type"] or "").capitalize(), r["n"], r["q"] or 0]
                for r in live.values("goods_type").annotate(n=Count("id"), q=Sum("quantity_given")).order_by("goods_type")]
    last = [[r.tracking_number,
             r.household.full_name if r.household else f"Brgy. {r.barangay.barangay_name if r.barangay else '-'} ({r.households_served} hh)",
             (r.household.barangay if r.household else (r.barangay.barangay_name if r.barangay else "")) or "-", r.get_goods_type_display(),
             r.quantity_given, r.get_claim_status_display(), _format_ph(r.distribution_date, "%b %d, %Y")]
            for r in all_qs.order_by("-distribution_date")[:recent]]
    return _section(
        title, kp, Spacer(1, 6),
        _table(["Claim status", "Releases", "Quantity"], by_status, [.5, .25, .25], "No relief records."),
        Spacer(1, 6),
        _table(["Goods type", "Releases", "Quantity"], by_goods, [.5, .25, .25], "No relief records."),
        Spacer(1, 6), _p(f"Most recent releases (up to {recent})", NOTE),
        _table(["Tracking no.", "Recipient", "Barangay", "Goods", "Qty", "Status", "Date"],
               last, [.25, .19, .11, .09, .07, .14, .15], "No relief records."),
    )


def sec_stock():
    rows = [[s.get_goods_type_display(), s.unit, s.quantity, _format_ph(s.updated_at)] for s in ReliefStock.objects.all()]
    return _section("Relief Goods Storage (current stock)",
                    _table(["Goods type", "Unit", "Quantity on hand", "Last updated"], rows, [.34, .14, .26, .26], "No stock recorded."))


def sec_donations(disaster_id=None, recent=20):
    qs = Donation.objects.select_related("disaster_type")
    if disaster_id:
        qs = qs.filter(disaster_type_id=disaster_id)
    qs = _in_date_range(qs, "donation_date")
    by_status = [[dict(Donation.STATUS_CHOICES).get(r["status"], r["status"]), r["n"], r["q"] or 0]
                 for r in qs.values("status").annotate(n=Count("id"), q=Sum("quantity")).order_by("status")]
    last = [[d.donor_name, d.goods_type, f"{d.quantity} {d.unit}", d.donation_date.strftime("%b %d, %Y") if d.donation_date else "-",
             d.get_status_display(), d.disaster_type.disaster_type_name if d.disaster_type else "-"]
            for d in qs[:recent]]
    return _section(
        "Donations",
        _kpis([("Donations logged", qs.count()), ("Total quantity", qs.aggregate(t=Sum("quantity"))["t"] or 0)]),
        Spacer(1, 6),
        _table(["Status", "Donations", "Quantity"], by_status, [.5, .25, .25], "No donations."),
        Spacer(1, 6), _p(f"Most recent donations (up to {recent})", NOTE),
        _table(["Donor", "Goods", "Qty", "Date", "Status", "Disaster"], last, [.24, .17, .08, .15, .14, .22], "No donations."),
    )


def sec_centers(barangay=None):
    qs = EvacuationCenter.objects.order_by("barangay", "name")
    if barangay:
        qs = qs.filter(barangay__iexact=barangay)
    rows = []
    for c in qs:
        pct = round(c.current_occupancy / c.capacity * 100) if c.capacity else 0
        rows.append([c.name, c.barangay, f"{c.current_occupancy} / {c.capacity}", f"{pct}%", c.get_status_display()])
    return _section("Evacuation Centers",
                    _table(["Center", "Barangay", "Occupancy", "Used", "Status"], rows, [.32, .22, .16, .12, .18],
                           "No evacuation centers."))


def sec_attendance(barangay=None, disaster_id=None):
    ranged = _report_range() is not None
    if ranged:
        qs = _in_range(Attendance.objects.all(), "check_in_time").select_related("family_member", "evacuation_center")
    else:
        start = timezone.localtime(timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)
        qs = Attendance.objects.filter(check_in_time__gte=start).select_related("family_member", "evacuation_center")
    if barangay:
        qs = qs.filter(evacuation_center__barangay__iexact=barangay)
    if disaster_id:
        qs = qs.filter(disaster_type_id=disaster_id)
    rows = [[a.family_member.full_name, a.evacuation_center.name, _format_ph(a.check_in_time, "%I:%M %p"),
             _format_ph(a.check_out_time, "%I:%M %p") or "-", a.attendance_status]
            for a in qs.order_by("-check_in_time")[:60]]
    return _section(
        "Evacuation Attendance" if ranged else "Evacuation Attendance (today)",
        _kpis([("Check-ins" if ranged else "Check-ins today", qs.count()), ("Currently present", qs.filter(attendance_status="Present").count()),
               ("Checked out", qs.filter(attendance_status="Checked Out").count())]),
        Spacer(1, 6),
        _table(["Name", "Center", "Check-in", "Check-out", "Status"], rows, [.28, .27, .13, .13, .19], "No check-ins in this period." if ranged else "No check-ins today."),
    )


def sec_disasters():
    rows = [[d.disaster_type_name, d.start_date or "-", d.end_date or "-", d.get_status_display(),
             d.relief_distributions.count(), d.donations.count(), d.attendance_records.count()]
            for d in DisasterType.objects.order_by("-start_date", "disaster_type_name")]
    return _section("Disaster Situations",
                    _table(["Disaster", "Start", "End", "Status", "Relief", "Donations", "Check-ins"],
                           rows, [.28, .13, .13, .11, .10, .13, .12], "No disaster situations recorded."))


def sec_routes():
    qs = EvacuationRoute.objects.select_related("evacuation_center")
    rows = [[r.start_location, r.evacuation_center.name, r.route_distance or "-", r.estimated_time or "-",
             r.get_road_condition_display(), r.get_route_status_display()] for r in qs[:60]]
    return _section("Evacuation Routes",
                    _table(["From", "To center", "Distance", "Est. time", "Road condition", "Route status"],
                           rows, [.22, .24, .11, .11, .16, .16], "No routes pinned."))


def sec_written(w):
    """The title / content typed into the Generate Report form."""
    out = []
    if w["title"]:
        out.append(Paragraph(escape(w["title"]), ParagraphStyle(
            "wt", parent=_base, fontName="Helvetica-Bold", fontSize=15, leading=19,
            textColor=colors.black, spaceBefore=10, spaceAfter=3)))
    meta = f"Disaster: {w['disaster']}" if w["disaster"] else ""
    if meta:
        out.append(_p(meta, NOTE))
    if w["content"]:
        out += [Spacer(1, 5), Paragraph(escape(w["content"]).replace("\n", "<br/>"), _base)]
    return out + [Spacer(1, 6)]


def sec_resident(h):
    prof = [
        ["Household code", h.household_code], ["Representative", h.full_name], ["Mobile", h.mobile_number],
        ["Barangay / Purok", f"{h.barangay or '-'} / {h.purok or '-'}"],
        ["Address", h.address_line or "-"], ["Landmark", h.landmark or "-"],
        ["Dwelling", h.get_dwelling_type_display() or "-"],
        ["Registration status", h.get_status_display()],
    ]
    members = [[m.full_name, m.get_relation_display(), m.age,
                ", ".join(f for f in ["PWD" if m.is_pwd else "", "Pregnant" if m.is_pregnant else "",
                                      "Elderly" if m.is_elderly else "", "Child<5" if m.is_child_under5 else ""] if f) or "-"]
               for m in h.family_members.all()]
    relief = [[r.tracking_number, r.get_goods_type_display(), r.quantity_given, r.get_claim_status_display(),
               _format_ph(r.distribution_date, "%b %d, %Y")]
              for r in ReliefDistribution.objects
              .filter(Q(household=h))
              .exclude(claim_status="cancelled").order_by("-distribution_date")]
    att = [[a.family_member.full_name, a.evacuation_center.name, _format_ph(a.check_in_time),
            _format_ph(a.check_out_time) or "-", a.attendance_status]
           for a in h.attendance_records.select_related("family_member", "evacuation_center").order_by("-check_in_time")[:15]]
    return (
        _section("My Household", _table(["Item", "Details"], prof, [.3, .7]))
        + _section("Household Members", _table(["Name", "Relation", "Age", "Priority"], members, [.38, .22, .1, .3]))
        + _section("My Relief Goods", _table(["Tracking no.", "Goods", "Qty", "Status", "Date"], relief,
                                             [.28, .16, .1, .26, .2], "No relief received yet."))
        + _section("My Evacuation Check-ins", _table(["Member", "Center", "Check-in", "Check-out", "Status"], att,
                                                      [.22, .22, .22, .22, .12], "No check-ins."))
    )


# --------------------------------------------------------- who is asking?
ROLE_LABEL = {
    "resident": "Resident", "purok": "Purok President", "barangay": "Barangay Staff",
    "cswd": "CSWD Personnel", "drrm": "DRRM Officer", "admin": "Administrator",
}


def _resolve_requester(mobile="", username=""):
    """Returns (ctx dict, None) or (None, JsonResponse error)."""
    mobile = (mobile or "").strip()
    username = (username or "").strip()

    if mobile:
        h = Household.objects.filter(mobile_number=mobile).first()
        if not h:
            return None, JsonResponse({"success": False, "message": "Household not found."}, status=404)
        return {"role": "resident", "name": h.full_name, "household": h, "user": None,
                "scope": f"Household {h.household_code}"}, None

    if not username:
        return None, JsonResponse({"success": False, "message": "username or mobile_number is required."}, status=400)

    user = User.objects.filter(username=username).first()
    if not user:
        return None, JsonResponse({"success": False, "message": "User not found."}, status=404)

    role = ""
    g = user.groups.first()
    if g:
        role = GROUP_ROLE_MAP.get(g.name.strip().lower(), "")
    if not role and user.is_superuser:
        role = "admin"
    if not role:
        return None, JsonResponse({"success": False, "message": "This account has no recognized role."}, status=403)

    ctx = {"role": role, "name": user.get_full_name() or user.username, "user": user,
           "barangay": "", "purok": "", "scope": "City-wide"}
    if role in ("purok", "barangay"):
        ctx["barangay"] = _match_barangay(user.first_name)
        if not ctx["barangay"]:
            return None, JsonResponse({"success": False,
                "message": "Set this account's First Name to its barangay in Django admin > Users."}, status=403)
        ctx["scope"] = f"Brgy. {ctx['barangay']}"
        if role == "purok":
            ctx["purok"] = _purok_for_username(username, ctx["barangay"])
            if ctx["purok"]:
                ctx["scope"] += f", {ctx['purok']}"
    return ctx, None


# ------------------------------------------------------------- PDF builder
def build_report_pdf(ctx, disaster_id=None, written=None, date_from=None, date_to=None):
    role = ctx["role"]
    _section_state.n = 0  # restart the I., II., III. numbering for this report
    _set_report_range(date_from, date_to)
    now = _format_ph(timezone.now(), "%B %d, %Y %I:%M %p")
    disaster = DisasterType.objects.filter(pk=disaster_id).first() if disaster_id else None

    complete = Household.objects.filter(registration_complete=True)
    confirmed = complete.filter(status="confirmed")
    story = sec_written(written) if written else []

    if role == "resident":
        story += sec_resident(ctx["household"])
        title = "Household Report"
    elif role == "purok":
        qs = complete.filter(barangay__iexact=ctx["barangay"])
        if ctx["purok"]:
            qs = qs.filter(purok__iexact=ctx["purok"])
        story += sec_registration(qs)
        story += sec_vulnerability(qs)
        story += sec_households(qs)
        story += sec_relief(qs, disaster_id)
        title = "Purok Registration Report"
    elif role == "barangay":
        b = ctx["barangay"]
        qs = complete.filter(barangay__iexact=b)
        story += sec_registration(qs, Household.objects.filter(registration_complete=False, barangay__iexact=b))
        story += sec_vulnerability(qs.filter(status="confirmed"))
        story += sec_households(qs.exclude(status="pending"), "Households (reviewed by Purok President)")
        story += sec_relief(qs, disaster_id)
        story += sec_centers(b)
        story += sec_attendance(b, disaster_id)
        title = "Barangay Report"
    elif role == "cswd":
        story += sec_registration(confirmed)
        story += sec_vulnerability(confirmed)
        story += sec_by_barangay(confirmed)
        story += sec_relief(confirmed, disaster_id)
        story += sec_stock()
        story += sec_donations(disaster_id)
        story += sec_centers()
        story += sec_disasters()
        title = "CSWD Relief & Vulnerability Report"
    elif role == "drrm":
        story += sec_registration(confirmed)
        story += sec_vulnerability(confirmed)
        story += sec_by_barangay(confirmed)
        story += sec_disasters()
        story += sec_centers()
        story += sec_routes()
        story += sec_attendance(None, disaster_id)
        title = "DRRM Situation Report"
    else:  # admin: everything
        story += sec_registration(complete, Household.objects.filter(registration_complete=False))
        story += sec_vulnerability(confirmed)
        story += sec_by_barangay(confirmed)
        story += sec_relief(complete, disaster_id)
        story += sec_stock()
        story += sec_donations(disaster_id)
        story += sec_disasters()
        story += sec_centers()
        story += sec_routes()
        story += sec_attendance(None, disaster_id)
        title = "GeoAid System Report"

    front = _letterhead(role, title, ctx["name"], ctx["scope"], now,
                        disaster.disaster_type_name if disaster else "", _period_text())
    back = _signature_block(ctx["name"], role)

    header_text = (f"City Social Welfare and Development Office  |  {title}" if role == "cswd"
                   else f"GeoAid  |  {title}")
    author = "CSWD - City of Iligan" if role == "cswd" else "GeoAid"

    buf = io.BytesIO()
    doc = BaseDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                          topMargin=16 * mm, bottomMargin=20 * mm, title=f"{title}", author=author)
    # Pages 2+ leave room at the top for the running header.
    first = PageTemplate(id="first", frames=[Frame(18 * mm, 20 * mm, PAGE_W, A4[1] - 36 * mm, id="f1")])
    later = PageTemplate(id="later", frames=[Frame(18 * mm, 20 * mm, PAGE_W, A4[1] - 40 * mm, id="f2")])
    doc.addPageTemplates([first, later])

    class Canvas(_NumberedCanvas):
        footer_text = f"GeoAid | {title} | {ROLE_LABEL[role]}"

    Canvas.header_text = header_text
    Canvas.show_logo = role in LOGO_ROLES

    from reportlab.platypus import NextPageTemplate
    doc.build([NextPageTemplate("later")] + front + story + back, canvasmaker=Canvas)
    return buf.getvalue(), title


# ------------------------------------------------------------------- views
def _pdf_cors(resp):
    resp["Access-Control-Allow-Origin"] = "*"
    resp["Access-Control-Expose-Headers"] = "Content-Disposition"
    return resp


@csrf_exempt
def report_pdf(request):
    """
    GET  /api/reports/pdf/?username=...
         -> downloadable PDF built from live data for that user's role.
    POST /api/reports/pdf/   {username, title, content, disaster_type_id}
         -> same PDF, with the title and content typed in the Generate Report
            form printed at the top. (A copy is kept in the Report table.)
    """
    if request.method == "OPTIONS":
        return _cors_preflight()
    if request.method not in ("GET", "POST"):
        return _pdf_cors(JsonResponse({"success": False, "message": "GET or POST required."}, status=405))

    written = None
    disaster_id = None
    fname_tag = ""

    if request.method == "POST":
        try:
            data = json.loads(request.body or "{}")
        except ValueError:
            return _pdf_cors(JsonResponse({"success": False, "message": "Invalid JSON."}, status=400))
        username = data.get("username")
        mobile = ""
        title = (data.get("title") or "").strip()
        content = (data.get("content") or "").strip()
        # Title and content are optional; with neither, the PDF is just the
        # live data for the role (same as the GET version).
        did = str(data.get("disaster_type_id") or "").strip()
        disaster_id = int(did) if did.isdigit() else None
        raw_from, raw_to = data.get("date_from"), data.get("date_to")
    else:
        username = request.GET.get("username")
        mobile = request.GET.get("mobile_number")
        v = (request.GET.get("disaster_type_id") or "").strip()
        disaster_id = int(v) if v.isdigit() else None
        raw_from, raw_to = request.GET.get("date_from"), request.GET.get("date_to")

    # Optional report period (YYYY-MM-DD); either end may be left empty.
    date_from = parse_date(str(raw_from).strip()) if raw_from else None
    date_to = parse_date(str(raw_to).strip()) if raw_to else None
    if (raw_from and not date_from) or (raw_to and not date_to):
        return _pdf_cors(JsonResponse({"success": False, "message": "Dates must look like 2026-11-30."}, status=400))
    if date_from and date_to and date_from > date_to:
        return _pdf_cors(JsonResponse({"success": False, "message": "The start date must be on or before the end date."}, status=400))

    ctx, err = _resolve_requester(mobile, username)
    if err:
        return _pdf_cors(err)

    if request.method == "POST" and (title or content):
        disaster = DisasterType.objects.filter(pk=disaster_id).first() if disaster_id else None
        Report.objects.create(user=ctx["user"], disaster_type=disaster,
                              title=(title or "Untitled report")[:200], content=content)
        written = {
            "title": title, "content": content,
            "disaster": disaster.disaster_type_name if disaster else "",
        }
        if title:
            fname_tag = "_" + re.sub(r"[^A-Za-z0-9]+", "_", title)[:40].strip("_")

    pdf, _title = build_report_pdf(ctx, disaster_id, written, date_from, date_to)
    fname = (f"GeoAid{fname_tag or '_' + ROLE_LABEL[ctx['role']].replace(' ', '_')}"
             f"_Report_{timezone.localdate():%Y%m%d}.pdf")
    resp = HttpResponse(pdf, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{fname}"'
    return _pdf_cors(resp)