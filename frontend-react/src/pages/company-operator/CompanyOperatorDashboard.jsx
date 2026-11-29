import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Activity,
  ListOrdered,
  AlertCircle,
  Bell,
  Bus,
  CalendarDays,
  CheckCircle2,
  ChevronRight,
  Clock3,
  LayoutDashboard,
  LogOut,
  Menu,
  RefreshCw,
  ShieldCheck,
  Users,
  X,
} from 'lucide-react';
import { Navigate, useLocation, useNavigate } from 'react-router-dom';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import SeatSummary from './SeatSummary';
import StageBoard from './StageBoard';
import { walkInDesk } from '../../utils/seatSummary';
import Modal from '../../components/ui/Modal';
import useAsyncData from '../../hooks/useAsyncData';
import { deriveStatus } from '../../utils/loadStatus';
import { confirmTripCancel } from '../../utils/tripCancel';
import { useAuth } from '../../context/AuthContext';
import { bookedSeatsOf } from '../company-manager/companyData';
import { MAX_SEATS_PER_BOOKING } from '../../utils/payment';
import './CompanyOperatorDashboard.css';
import SeatMap from '../../components/SeatMap';
import { TripBusPicker, useCompanyBuses } from '../../components/Fleet';
import FieldNote from '../../components/FieldNote';
import { checkPhone, PHONE_HINT } from '../../utils/inputRules';
import { DRIVER_LABEL, DRIVERS_LABEL } from '../../utils/roleLabels';

const sectionByPath = {
  '/company-operator': 'overview',
  '/company-operator/overview': 'overview',
  '/company-operator/bookings': 'bookings',
  '/company-operator/trips': 'departures',
  '/company-operator/departures': 'departures',
  '/company-operator/drivers': 'drivers',
  '/company-operator/capacity': 'capacity',
  '/company-operator/operations': 'operations',
  '/company-operator/queue': 'queue',
  // The sidebar's Boarding link: walk-in Book & board lives on the capacity desk.
  '/company-operator/boarding': 'capacity',
};

const pathBySection = {
  overview: '/company-operator',
  bookings: '/company-operator/bookings',
  departures: '/company-operator/trips',
  drivers: '/company-operator/drivers',
  capacity: '/company-operator/capacity',
  operations: '/company-operator/operations',
  queue: '/company-operator/queue',
};

const formatDate = (value) => {
  if (!value) return '—';

  return new Date(value).toLocaleString('en-KE', {
    dateStyle: 'medium',
    timeStyle: 'short',
  });
};

const formatShortDate = (value) => {
  if (!value) return '—';

  return new Date(value).toLocaleString('en-KE', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  });
};

const getBookingId = (booking) =>
  booking.booking_id ?? booking.id ?? booking.booking?.id;

const getBookingDriver = (booking) =>
  booking.driver_name || booking.driver?.name || '';

const getBookingRoute = (booking) => {
  if (booking.route_name) return booking.route_name;

  if (booking.route) {
    if (typeof booking.route === 'string') return booking.route;
    if (booking.route.name) return booking.route.name;
  }

  const origin =
    booking.pickup_location ||
    booking.pickup ||
    booking.start_point ||
    booking.route_details?.start_point;

  const destination =
    booking.destination ||
    booking.end_point ||
    booking.route_details?.end_point;

  if (origin && destination) {
    return `${origin} → ${destination}`;
  }

  return 'Route information unavailable';
};

const getBookingSeats = (booking) =>
  booking.seats ?? booking.number_of_seats ?? booking.seat_count ?? 1;

const getBookingStatus = (booking) =>
  String(booking.status || 'pending').toLowerCase();

const getTripRoute = (trip) => {
  const route = trip.route_details;

  if (route?.name) return route.name;

  if (route?.start_point && route?.end_point) {
    return `${route.start_point} → ${route.end_point}`;
  }

  return trip.route_name || 'Route unavailable';
};

const statusLabel = (status) => {
  const labels = {
    scheduled: 'Scheduled',
    boarding: 'Boarding',
    departed: 'Departed',
    completed: 'Completed',
    cancelled: 'Cancelled',
  };

  return labels[String(status).toLowerCase()] || status || 'Unknown';
};

function StatusBadge({ status }) {
  const normalized = String(status || '').toLowerCase();

  return (
    <span className={`operator-status operator-status-${normalized}`}>
      <span className="operator-status-dot" />
      {statusLabel(status)}
    </span>
  );
}

const navigation = [
  { id: 'overview', label: 'Overview', icon: LayoutDashboard },
  { id: 'bookings', label: 'Bookings', icon: Bell },
  { id: 'departures', label: 'Departures', icon: CalendarDays },
  { id: 'drivers', label: DRIVERS_LABEL, icon: Users },
  { id: 'capacity', label: 'Capacity', icon: Bus },
  { id: 'operations', label: 'Operations', icon: Activity },
  { id: 'queue', label: 'Stage queue', icon: ListOrdered },
];

function OperatorShell({
  user,
  companyName,
  activeSection,
  setActiveSection,
  onLogout,
  children,
}) {
  const [mobileOpen, setMobileOpen] = useState(false);

  const selectSection = (section) => {
    setActiveSection(section);
    setMobileOpen(false);
  };

  return (
    <div className="operator-app">
      <aside
        className={`operator-sidebar ${
          mobileOpen ? 'operator-sidebar-open' : ''
        }`}
      >
        <div className="operator-brand">
          <div className="operator-brand-mark">
            <Bus size={21} />
          </div>

          <div>
            <strong>CONNECT</strong>
            <span>Operations</span>
          </div>
        </div>

        <div className="operator-company-card">
          <span>Company</span>
          <strong>{companyName}</strong>
          <small>Operator workspace</small>
        </div>

        <nav className="operator-nav" aria-label="Operations navigation">
          <span className="operator-nav-label">Workspace</span>

          {navigation.map((item) => {
            const Icon = item.icon;

            return (
              <button
                key={item.id}
                type="button"
                className={`operator-nav-item ${
                  activeSection === item.id
                    ? 'operator-nav-item-active'
                    : ''
                }`}
                onClick={() => selectSection(item.id)}
              >
                <Icon size={18} />
                <span>{item.label}</span>

                {item.id === 'bookings' && (
                  <ChevronRight size={15} className="operator-nav-arrow" />
                )}
              </button>
            );
          })}
        </nav>

        <div className="operator-sidebar-bottom">
          <div className="operator-user-card">
            <div className="operator-user-avatar">
              {(user?.username || 'O').charAt(0).toUpperCase()}
            </div>

            <div>
              <strong>{user?.username || 'Operator'}</strong>
              <span>Company Operator</span>
            </div>
          </div>

          <button
            type="button"
            className="operator-logout"
            onClick={onLogout}
          >
            <LogOut size={17} />
            Sign out
          </button>
        </div>
      </aside>

      {mobileOpen && (
        <button
          type="button"
          className="operator-mobile-backdrop"
          onClick={() => setMobileOpen(false)}
          aria-label="Close navigation"
        />
      )}

      <main className="operator-main">
        <header className="operator-topbar">
          <button
            type="button"
            className="operator-menu-button"
            onClick={() => setMobileOpen(true)}
            aria-label="Open navigation"
          >
            <Menu size={20} />
          </button>

          <div className="operator-topbar-title">
            <span>Company operations</span>
            <strong>
              {navigation.find((item) => item.id === activeSection)?.label ||
                'Overview'}
            </strong>
          </div>

          <div className="operator-topbar-right">
            <div className="operator-live-indicator">
              <span />
              Live
            </div>

            <div className="operator-topbar-user">
              <div className="operator-topbar-avatar">
                {(user?.username || 'O').charAt(0).toUpperCase()}
              </div>

              <div>
                <strong>{user?.username || 'Operator'}</strong>
                <span>Operator</span>
              </div>
            </div>
          </div>
        </header>

        <div className="operator-content">{children}</div>
      </main>
    </div>
  );
}

function StatCard({ icon: Icon, label, value, detail, tone = 'green' }) {
  return (
    <article className="operator-stat-card">
      <div className={`operator-stat-icon operator-stat-${tone}`}>
        <Icon size={19} />
      </div>

      <div className="operator-stat-copy">
        <span>{label}</span>
        <strong>{value}</strong>
        <small>{detail}</small>
      </div>
    </article>
  );
}

function NewBookingCard({ booking, onAssign }) {
  const bookingId = getBookingId(booking);

  return (
    <article className="operator-booking-alert">
      <div className="operator-booking-alert-icon">
        <Bell size={19} />
      </div>

      <div className="operator-booking-alert-content">
        <div className="operator-booking-alert-heading">
          <div>
            <span className="operator-eyebrow">New booking</span>
            <h3>#{bookingId || '—'}</h3>
          </div>

          <StatusBadge status={getBookingStatus(booking)} />
        </div>

        <strong className="operator-booking-route">
          {getBookingRoute(booking)}
        </strong>

        <div className="operator-booking-meta">
          <span>
            <Users size={14} />
            {getBookingSeats(booking)} seat
            {Number(getBookingSeats(booking)) === 1 ? '' : 's'}
          </span>

          <span>
            <Clock3 size={14} />
            {formatDate(booking.created_at || booking.created)}
          </span>

          {booking.pickup_location && (
            <span>
              <Activity size={14} />
              {booking.pickup_location}
            </span>
          )}
        </div>
      </div>

      <button
        type="button"
        className="operator-primary-button"
        onClick={() => onAssign(booking)}
      >
        Assign driver
        <ChevronRight size={16} />
      </button>
    </article>
  );
}

function BookingRow({
  booking,
  onAssign,
  onConfirmCash,
  confirmingCash,
  onSetStageDeparture,
  departingBooking,
}) {
  const bookingId = getBookingId(booking);
  const driver = getBookingDriver(booking);
  const status = getBookingStatus(booking);
  const paymentMethod = String(
    booking.payment_method || booking.payment?.method || ''
  ).toLowerCase();
  const paymentStatus = String(
    booking.payment_status || booking.payment?.status || ''
  ).toLowerCase();

  // Money is not an operator job; flip to true to bring the button back.
  const operatorHandlesMoney = false;
  const canConfirmCash =
    operatorHandlesMoney &&
    bookingId &&
    paymentMethod === 'cash' &&
    paymentStatus === 'pending' &&
    ['pending', 'confirmed'].includes(status);

  // The stage-departure clock only matters once the bus is
  // boarding and the booking is actually on board.
  const canSetDeparture =
    bookingId && driver && status === 'confirmed';

  const stageDepartureAt =
    booking.stage_departure_at || booking.stageDepartureAt || null;

  return (
    <article className="operator-booking-row">
      <div className="operator-booking-main">
        <div className="operator-booking-id">
          <span>Booking</span>
          <strong>#{bookingId || '—'}</strong>
        </div>

        <div className="operator-booking-route-cell">
          <strong>{getBookingRoute(booking)}</strong>
          <span>
            {getBookingSeats(booking)} seat
            {Number(getBookingSeats(booking)) === 1 ? '' : 's'}
            {paymentMethod ? ` · ${paymentMethod}` : ''}
          </span>
        </div>
      </div>

      <div className="operator-booking-driver">
        <span>{DRIVER_LABEL}</span>
        <strong>{driver || 'Not assigned'}</strong>
      </div>

      <StatusBadge status={getBookingStatus(booking)} />

      {(!driver ||
        (booking.trip_id &&
          ['pending', 'confirmed'].includes(status))) && (
        <button
          type="button"
          className="operator-small-button"
          onClick={() => onAssign(booking)}
        >
          {driver ? 'Move / reassign' : 'Assign'}
        </button>
      )}

      {canConfirmCash && (
        <button
          type="button"
          className="operator-small-button operator-small-button-accent"
          onClick={() => onConfirmCash(booking)}
          disabled={confirmingCash === bookingId}
          title="Mark the cash handed to the conductor as received"
        >
          {confirmingCash === bookingId
            ? 'Confirming…'
            : 'Confirm cash'}
        </button>
      )}

      {canSetDeparture && (
        <label
          className="operator-booking-departure"
          title={
            stageDepartureAt
              ? `Stage departure set: ${new Date(stageDepartureAt).toLocaleTimeString()}`
              : 'Tell passengers when the bus leaves this stage'
          }
        >
          <span>Leaves stage</span>
          <select
            value=""
            disabled={departingBooking === bookingId}
            onChange={(e) => {
              if (e.target.value) {
                onSetStageDeparture(booking, Number(e.target.value));
              }
            }}
          >
            <option value="">
              {departingBooking === bookingId
                ? 'Setting…'
                : stageDepartureAt
                  ? `Set ${new Date(stageDepartureAt).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
                  : 'Set time'}
            </option>
            <option value="0">Now (departing)</option>
            <option value="5">In 5 minutes</option>
            <option value="10">In 10 minutes</option>
            <option value="15">In 15 minutes</option>
            <option value="30">In 30 minutes</option>
          </select>
        </label>
      )}
    </article>
  );
}

function TripCard({ trip, onStatusChange, updating }) {
  return (
    <article className="operator-trip-card">
      <div className="operator-trip-card-top">
        <div className="operator-trip-icon">
          <Bus size={19} />
        </div>

        <div className="operator-trip-main">
          <span className="operator-eyebrow">Departure</span>
          <h3>{getTripRoute(trip)} <small style={{ opacity: 0.65, fontWeight: 600 }}>#{trip.id}</small></h3>
        </div>

        <StatusBadge status={trip.status} />
      </div>

      <div className="operator-trip-details">
        <div>
          <span>Departure</span>
          <strong>{formatShortDate(trip.departure_at)}</strong>
        </div>

        <div>
          <span>{DRIVER_LABEL}</span>
          <strong>{trip.driver_name || 'Not assigned'}</strong>
        </div>

        <div>
          <span>Capacity</span>
          <strong>{trip.capacity || '—'} seats</strong>
        </div>
      </div>

      <div className="operator-trip-actions">
        {String(trip.status || '').toLowerCase() === 'boarding' && (
          <button
            type="button"
            className="operator-primary-button"
            onClick={() => onStatusChange(trip, 'departed')}
            disabled={updating}
          >
            {updating ? 'Confirming…' : 'Confirm bus departure'}
          </button>
        )}
        <label htmlFor={`trip-status-${trip.id}`}>
          Operational status
        </label>

        <select
          id={`trip-status-${trip.id}`}
          value={trip.status || 'scheduled'}
          onChange={(event) => onStatusChange(trip, event.target.value)}
          disabled={
            updating ||
            trip.status === 'completed' ||
            trip.status === 'cancelled'
          }
        >
          <option value="scheduled">Scheduled</option>
          <option value="boarding">Boarding</option>
          <option value="departed">Departed</option>
          <option value="completed">Completed</option>
          <option value="cancelled">Cancelled</option>
        </select>
      </div>
    </article>
  );
}

// Who sits where, and blocking seats for walk-ins or staff (loads on demand).
function TripSeats({ trip }) {
  const [open, setOpen] = useState(false);
  if (!['scheduled', 'boarding'].includes(String(trip.status).toLowerCase())) return null;
  return (
    <div className="operator-seats">
      <button type="button" className="operator-seats-toggle" aria-expanded={open}
        onClick={() => setOpen((v) => !v)}>
        {open ? 'Hide seat map' : 'Seat map'}
      </button>
      {open && <SeatMap tripId={trip.id} mode="manage" />}
    </div>
  );
}


function WalkInForm({ trip, onDone, onSettled, blockedReason = '' }) {
  const [phone, setPhone] = useState('');
  const [seats, setSeats] = useState('1');
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState('');
  const [ok, setOk] = useState(false);

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setMsg('');
    setOk(false);
    try {
      const res = await apiRequest(`/bookings/walk-in/${trip.id}/`, {
        method: 'POST',
        body: { phone_number: phone.trim(), seats: Number(seats) },
        silent: true,
      });
      setOk(true);
      setMsg(`Boarded ${res?.booking_number || ''} · ${res?.seats_remaining ?? '?'} seats left`);
      setPhone('');
      setSeats('1');
      if (onDone) onDone();
    } catch (err) {
      setMsg(err?.message || 'Could not book this passenger');
    } finally {
      setBusy(false);
      if (onSettled) onSettled();
    }
  };

  return (
    <form className="operator-walkin" onSubmit={submit}>
      <strong>Book at stage (cash)</strong>
      <div className="operator-walkin-row">
        <label className="operator-walkin-field operator-walkin-phone">
          <span>Passenger phone</span>
          <input
            type="tel"
            inputMode="tel"
            maxLength={16}
            autoComplete="tel"
            placeholder="e.g. 0712345678"
            aria-describedby={`walkin-phone-note-${trip.id}`}
            aria-invalid={Boolean(phone.trim() && checkPhone(phone))}
            value={phone}
            onChange={(e) => setPhone(e.target.value)}
            required
          />
        </label>
        <label className="operator-walkin-field">
          <span>Seats</span>
          <input
            type="number"
            min="1"
            max={MAX_SEATS_PER_BOOKING}
            value={seats}
            onChange={(e) => setSeats(e.target.value)}
          />
        </label>
        <button
          type="submit"
          disabled={busy || Boolean(checkPhone(phone)) || Boolean(blockedReason)}
          aria-describedby={blockedReason ? `walkin-blocked-${trip.id}` : undefined}
        >
          {busy ? 'Booking…' : 'Book & board'}
        </button>
      </div>
      <FieldNote id={`walkin-phone-note-${trip.id}`} value={phone} error={checkPhone(phone)}
        hint={`The passenger's own phone: their ticket and boarding PIN go to it. ${PHONE_HINT}`} />
      {blockedReason && (
        <small id={`walkin-blocked-${trip.id}`} className="walkin-blocked">{blockedReason}</small>
      )}
      {msg && (
        <small role={ok ? 'status' : 'alert'} className={ok ? 'walkin-ok' : 'walkin-err'}>
          {msg}
        </small>
      )}
    </form>
  );
}

// Seat summary and walk-in share one server answer, so a refused or accepted
// walk-in refreshes the open-seat count the operator sees.
function TripSeatDesk({ trip, onDone }) {
  const query = useAsyncData(
    () => apiRequest(`/companies/trips/${trip.id}/seat-summary/`, { silent: true }),
    [trip.id],
  );
  const desk = walkInDesk(trip.status, query.data);
  return (
    <>
      <SeatSummary query={query} />
      {desk.showForm ? (
        <WalkInForm
          trip={trip}
          onDone={onDone}
          onSettled={query.reload}
          blockedReason={desk.reason}
        />
      ) : (
        desk.reason && <small className="walkin-blocked">{desk.reason}</small>
      )}
    </>
  );
}

const TRIP_HISTORY_DAYS = 30;

const tripIsOutsideHistory = (trip) => {
  const departure = trip?.departure_at
    ? new Date(trip.departure_at).getTime()
    : NaN;
  if (Number.isNaN(departure)) return false;
  return departure < Date.now() - TRIP_HISTORY_DAYS * 24 * 3600 * 1000;
};

export default function CompanyOperatorDashboard() {
  const { user, logout } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();

  const pathname = location.pathname.replace(/\/+$/, '') || '/company-operator';
  const activeSection = sectionByPath[pathname];
  const setActiveSection = (section) => {
    const path = pathBySection[section];
    if (path) navigate(path);
  };
  const [trips, setTrips] = useState([]);
  const [drivers, setDrivers] = useState([]);
  const [bookings, setBookings] = useState([]);
  const [incidents, setIncidents] = useState([]);
  const [scheduleExceptions, setScheduleExceptions] = useState([]);
  const [dataLoadedAt, setDataLoadedAt] = useState(0);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');
  const [assigningBooking, setAssigningBooking] = useState(null);
  const [moveTarget, setMoveTarget] = useState('');
  const [moveSearch, setMoveSearch] = useState('');
  const [movingBooking, setMovingBooking] = useState(false);
  const [moveError, setMoveError] = useState('');
  const [selectedDriver, setSelectedDriver] = useState('');
  const [savingAssignment, setSavingAssignment] = useState(false);
  const [updatingTrip, setUpdatingTrip] = useState(null);

  const companyId =
    user?.company_id || user?.company?.id || user?.company;
  const { buses } = useCompanyBuses(companyId);

  const loadOperations = useCallback(
    async (showRefresh = false) => {
      if (!companyId) {
        setError(
          'Your operator account is not assigned to a company.'
        );
        setLoading(false);
        return;
      }

      if (showRefresh) {
        setRefreshing(true);
      } else {
        setLoading(true);
      }

      setError('');

      try {
        const [tripData, driverData, bookingData, incidentData, scheduleExceptionData] = await Promise.all([
          apiRequest(`/companies/${companyId}/trips/`, { silent: true }),
          apiRequest(`/drivers/?company_id=${companyId}`, { silent: true }),
          apiRequest(`/bookings/all/?company_id=${companyId}`, { silent: true }),
          apiRequest('/bookings/incidents/', { silent: true }),
          apiRequest(`/companies/${companyId}/schedule-exceptions/`, { silent: true }),
        ]);

        const operationalTrips = (
          Array.isArray(tripData) ? tripData : tripData?.results || []
        ).filter((trip) => !tripIsOutsideHistory(trip));
        const visibleTripIds = new Set(
          operationalTrips.map((trip) => String(trip.id))
        );

        setTrips(operationalTrips);

        setDrivers(
          Array.isArray(driverData)
            ? driverData
            : driverData?.results || []
        );

        setBookings(
          Array.isArray(bookingData)
            ? bookingData
            : bookingData?.results || []
        );
        setIncidents(
          (Array.isArray(incidentData)
            ? incidentData
            : incidentData?.results || []
          ).filter((incident) =>
            visibleTripIds.has(String(incident.trip))
          )
        );
        setScheduleExceptions(
          Array.isArray(scheduleExceptionData) ? scheduleExceptionData : []
        );
        setDataLoadedAt(Date.now());
      } catch (requestError) {
        setError(
          requestError?.message ||
            'Unable to load company operations right now.'
        );
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [companyId]
  );

  useEffect(() => {
    loadOperations();
  }, [loadOperations]);

  useEffect(() => {
    const interval = window.setInterval(() => {
      loadOperations(true);
    }, 30000);

    return () => window.clearInterval(interval);
  }, [loadOperations]);

  const activeBookings = useMemo(
    () =>
      bookings.filter(
        (booking) =>
          !['cancelled', 'completed', 'no_show'].includes(getBookingStatus(booking))
      ),
    [bookings]
  );

  const unassignedBookings = useMemo(
    () =>
      activeBookings.filter(
        (booking) => !getBookingDriver(booking)
      ),
    [activeBookings]
  );

  const newBookings = useMemo(
    () =>
      unassignedBookings
        .filter((booking) =>
          ['pending', 'confirmed', 'paid', 'held'].includes(
            getBookingStatus(booking)
          )
        )
        .slice(0, 5),
    [unassignedBookings]
  );

  const upcomingTrips = useMemo(
    () =>
      [...trips]
        .filter(
          (trip) =>
            !['completed', 'cancelled'].includes(
              String(trip.status).toLowerCase()
            )
        )
        .sort(
          (a, b) =>
            new Date(a.departure_at || 0) -
            new Date(b.departure_at || 0)
        ),
    [trips]
  );

  const boardingTrips = useMemo(
    () =>
      trips.filter(
        (trip) =>
          String(trip.status).toLowerCase() === 'boarding'
      ),
    [trips]
  );

  const activeTrips = useMemo(
    () =>
      trips.filter(
        (trip) =>
          !['completed', 'cancelled'].includes(
            String(trip.status).toLowerCase()
          )
      ),
    [trips]
  );

  const interventionItems = useMemo(() => {
    const activeIncidents = incidents
      .filter((incident) =>
        ['reported', 'investigating'].includes(
          String(incident.status || '').toLowerCase()
        )
      )
      .map((incident) => ({
        key: `incident-${incident.id}`,
        tripId: incident.trip,
        title: `${incident.incident_type || 'Incident'} · Trip #${incident.trip}`,
        detail: incident.description,
        label: `Incident · ${incident.status}`,
      }));

    const manualReviewTrips = trips
      .filter((trip) => {
        const departure = new Date(trip.departure_at || 0).getTime();
        return (
          String(trip.status || '').toLowerCase() === 'departed' &&
          dataLoadedAt - departure >= 12 * 60 * 60 * 1000 &&
          bookings.some(
            (booking) =>
              String(booking.trip_id) === String(trip.id) &&
              getBookingStatus(booking) === 'confirmed'
          )
        );
      })
      .map((trip) => ({
        key: `trip-review-${trip.id}`,
        tripId: trip.id,
        title: `Trip #${trip.id} needs review`,
        detail: `${getTripRoute(trip)} departed over 12 hours ago and still has confirmed bookings.`,
        label: 'Departure review',
      }));

    const generationIssues = scheduleExceptions.map((exception) => {
      const causes = [];
      if (exception.driver_unavailable_count) {
        causes.push(`${exception.driver_unavailable_count} departures skipped: driver unavailable`);
      }
      if (exception.driver_conflict_count) {
        causes.push(`${exception.driver_conflict_count} departures skipped: driver has a conflicting trip`);
      }
      return {
        key: `schedule-generation-${exception.schedule_id}`,
        title: `${exception.route_name} · Service template #${exception.schedule_id}`,
        detail: `${causes.join('; ')}. Check the assigned driver and trip schedule, then escalate to the company manager. No automatic reassignment was made.`,
        label: 'Schedule generation',
        action: 'Review departures',
      };
    });

    return [...activeIncidents, ...manualReviewTrips, ...generationIssues];
  }, [bookings, dataLoadedAt, incidents, scheduleExceptions, trips]);

  const handleStatusChange = async (trip, newStatus) => {
    if (trip.status === newStatus) return;
    if (!confirmTripCancel(newStatus)) return;

    setUpdatingTrip(trip.id);
    setError('');

    try {
      await apiRequest(
        `/companies/trips/${trip.id}/status/`,
        {
          method: 'POST',
          body: { status: newStatus },
        }
      );

      setTrips((current) =>
        current.map((item) =>
          item.id === trip.id
            ? { ...item, status: newStatus }
            : item
        )
      );
    } catch (requestError) {
      setError(
        requestError?.message ||
          'Unable to update trip status.'
      );
    } finally {
      setUpdatingTrip(null);
    }
  };

  /*
   * ------------------------------------------------------------
   * CONFIRM A CASH PAYMENT (operator)
   * ------------------------------------------------------------
   * The passenger picks "cash" when booking; the money is handed
   * to the conductor. This endpoint records the receipt so the
   * booking becomes boardable — previously curl-only.
   */
  const [confirmingCash, setConfirmingCash] = useState(null);

  const handleConfirmCash = async (booking) => {
    const bookingId = getBookingId(booking);
    if (!bookingId || confirmingCash) return;

    const seats = Number(getBookingSeats(booking)) || 1;
    const amount = Number(
      booking.total_amount ?? booking.amount ?? 0
    );
    const label =
      amount > 0
        ? `KES ${amount.toLocaleString()}`
        : `${seats} seat${seats === 1 ? '' : 's'}`;
    const ok = window.confirm(
      `Confirm cash payment for booking #${bookingId} (${label})? ` +
      'This marks it paid and lets the passenger board.'
    );
    if (!ok) return;

    setConfirmingCash(bookingId);
    setError('');

    try {
      await apiRequest(
        `/bookings/payments/${bookingId}/cash/confirm/`,
        { method: 'POST' }
      );
      await loadOperations(true);
    } catch (requestError) {
      setError(
        requestError?.message ||
          'Unable to confirm the cash payment.'
      );
    } finally {
      setConfirmingCash(null);
    }
  };

  /*
   * ------------------------------------------------------------
   * SET STAGE DEPARTURE (operator)
   * ------------------------------------------------------------
   * Per-booking "bus leaves this stage in N minutes" clock that
   * passengers see on their live map.
   */
  const [departingBooking, setDepartingBooking] = useState(null);

  const handleSetStageDeparture = async (booking, minutes) => {
    const bookingId = getBookingId(booking);
    if (!bookingId || departingBooking) return;

    setDepartingBooking(bookingId);
    setError('');

    try {
      const result = await apiRequest(
        `/bookings/${bookingId}/stage-departure/`,
        {
          method: 'POST',
          body: { minutes },
        }
      );

      // The bookings list payload does not carry this field,
      // so mirror it locally to give immediate feedback.
      const at = result?.stage_departure_at;
      if (at) {
        setBookings((current) =>
          current.map((item) =>
            getBookingId(item) === bookingId
              ? { ...item, stage_departure_at: at }
              : item
          )
        );
      }
    } catch (requestError) {
      setError(
        requestError?.message ||
          'Unable to set the stage departure time.'
      );
    } finally {
      setDepartingBooking(null);
    }
  };

  const openAssignment = (booking) => {
    setAssigningBooking(booking);
    setSelectedDriver(
      booking.driver_id ? String(booking.driver_id) : ''
    );
  };

  const closeAssignment = () => {
    if (savingAssignment) return;

    setAssigningBooking(null);
    setSelectedDriver('');
    setMoveTarget('');
    setMoveSearch('');
    setMoveError('');
  };

  const handleAssignDriver = async () => {
    if (!assigningBooking || !selectedDriver) return;

    const bookingId = getBookingId(assigningBooking);

    setSavingAssignment(true);
    setError('');

    try {
      await apiRequest(
        `/bookings/${bookingId}/assign-driver/`,
        {
          method: 'POST',
          body: {
            driver_id: Number(selectedDriver),
          },
        }
      );

      const driver = drivers.find(
        (item) =>
          Number(item.id) === Number(selectedDriver)
      );

      setBookings((current) =>
        current.map((booking) =>
          getBookingId(booking) === bookingId
            ? {
                ...booking,
                driver_id: driver?.id,
                driver_name:
                  driver?.name ||
                  driver?.username ||
                  'Assigned',
              }
            : booking
        )
      );

      closeAssignment();
    } catch (requestError) {
      setError(
        requestError?.message ||
          'Unable to assign the selected driver.'
      );
    } finally {
      setSavingAssignment(false);
    }
  };

  const getMoveTargets = () => {
    if (!assigningBooking) return [];
    const currentTripId = String(assigningBooking.trip_id ?? '');
    const needed = Number(getBookingSeats(assigningBooking) || 1);

    return trips
      .filter((trip) => {
        const st = String(trip.status || '').toLowerCase();
        return (
          ['scheduled', 'boarding'].includes(st) &&
          String(trip.id) !== currentTripId
        );
      })
      .map((trip) => {
        const taken = bookings
          .filter(
            (b) =>
              String(b.trip_id) === String(trip.id) &&
              getBookingStatus(b) !== 'cancelled'
          )
          .reduce((sum, b) => sum + Number(getBookingSeats(b) || 0), 0);
        return { trip, free: Number(trip.capacity || 0) - taken };
      })
      .filter(({ free }) => free >= needed);
  };

  const handleMoveBooking = async () => {
    if (!assigningBooking || !moveTarget) return;

    const bookingId = getBookingId(assigningBooking);

    setMovingBooking(true);
    setMoveError('');

    try {
      await apiRequest(`/bookings/${bookingId}/move-trip/`, {
        method: 'POST',
        body: { trip_id: Number(moveTarget) },
      });
      closeAssignment();
      await loadOperations(true);
    } catch (requestError) {
      setMoveError(
        requestError?.message || 'Unable to move the booking.'
      );
    } finally {
      setMovingBooking(false);
    }
  };

  const renderOverview = () => (
    <>
      <section className="operator-hero">
        <div>
          <span className="operator-eyebrow">
            Live operations
          </span>

          <h1>Today's operations</h1>

          <p>
            Boarding, departures and drivers across your routes, live.
          </p>
        </div>

        <button
          type="button"
          className="operator-refresh-button"
          onClick={() => loadOperations(true)}
          disabled={refreshing}
        >
          <RefreshCw
            size={17}
            className={refreshing ? 'operator-spin' : ''}
          />
          {refreshing ? 'Refreshing' : 'Refresh data'}
        </button>
      </section>

      <section className="operator-stat-grid">
        <StatCard
          icon={Bell}
          label="Pending assignment"
          value={unassignedBookings.length}
          detail="Bookings waiting for a driver"
          tone="blue"
        />

        <StatCard
          icon={CalendarDays}
          label="Active departures"
          value={activeTrips.length}
          detail="Trips still in operation"
          tone="green"
        />

        <StatCard
          icon={Bus}
          label="Boarding now"
          value={boardingTrips.length}
          detail="Trips currently boarding"
          tone="purple"
        />

        <StatCard
          icon={Users}
          label="Company drivers"
          value={drivers.length}
          detail="Existing drivers available"
          tone="amber"
        />
      </section>

      <div className="operator-overview-grid">
        <section className="operator-panel operator-panel-wide">
          <div className="operator-panel-heading">
            <div>
              <span className="operator-eyebrow">
                Action required
              </span>
              <h2>Booking queue</h2>
            </div>

            <button
              type="button"
              className="operator-text-button"
              onClick={() => setActiveSection('bookings')}
            >
              View queue
              <ChevronRight size={16} />
            </button>
          </div>

          {newBookings.length > 0 ? (
            <div className="operator-new-bookings">
              {newBookings.map((booking) => (
                <NewBookingCard
                  key={getBookingId(booking)}
                  booking={booking}
                  onAssign={openAssignment}
                />
              ))}
            </div>
          ) : (
            <div className="operator-clear-state">
              <div>
                <CheckCircle2 size={23} />
              </div>

              <div>
                <strong>No booking assignments waiting</strong>
                <span>
                  New passenger activity will appear here
                  automatically.
                </span>
              </div>
            </div>
          )}
        </section>

        <section className="operator-panel">
          <div className="operator-panel-heading">
            <div>
              <span className="operator-eyebrow">
                System
              </span>
              <h2>Operational health</h2>
            </div>
          </div>

          <div className="operator-health">
            <div className="operator-health-icon">
              <ShieldCheck size={21} />
            </div>

            <div>
              <strong>System operational</strong>
              <span>Live company data connected</span>
            </div>

            <span className="operator-health-dot" />
          </div>

          <div className="operator-health-list">
            <div>
              <span>Active bookings</span>
              <strong>{activeBookings.length}</strong>
            </div>

            <div>
              <span>Upcoming trips</span>
              <strong>{upcomingTrips.length}</strong>
            </div>

            <div>
              <span>Boarding</span>
              <strong>{boardingTrips.length}</strong>
            </div>
          </div>
        </section>
      </div>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">
              Departure board
            </span>
            <h2>Upcoming departures</h2>
          </div>

          <button
            type="button"
            className="operator-text-button"
            onClick={() => setActiveSection('departures')}
          >
            Open departures
            <ChevronRight size={16} />
          </button>
        </div>

        <div className="operator-trip-grid">
          {upcomingTrips.slice(0, 4).map((trip) => (
            <TripCard
              key={trip.id}
              trip={trip}
              onStatusChange={handleStatusChange}
              updating={updatingTrip === trip.id}
            />
          ))}

          {upcomingTrips.length === 0 && (
            <div className="operator-inline-empty">
              No upcoming departures are currently available.
            </div>
          )}
        </div>
      </section>
    </>
  );

  const renderBookings = () => (
    <>
      <section className="operator-page-heading">
        <div>
          <span className="operator-eyebrow">
            Booking desk
          </span>
          <h1>Bookings</h1>
          <p>
            Monitor active passenger bookings and assign
            existing company drivers.
          </p>
        </div>

        <button
          type="button"
          className="operator-refresh-button"
          onClick={() => loadOperations(true)}
          disabled={refreshing}
        >
          <RefreshCw
            size={17}
            className={refreshing ? 'operator-spin' : ''}
          />
          Refresh
        </button>
      </section>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">
              Active queue
            </span>
            <h2>{activeBookings.length} active bookings</h2>
          </div>

          <div className="operator-count-chip">
            {unassignedBookings.length} unassigned
          </div>
        </div>

        <div className="operator-booking-list">
          {activeBookings.map((booking) => (
            <BookingRow
              key={getBookingId(booking)}
              booking={booking}
              onAssign={openAssignment}
              onConfirmCash={handleConfirmCash}
              confirmingCash={confirmingCash}
              onSetStageDeparture={handleSetStageDeparture}
              departingBooking={departingBooking}
            />
          ))}

          {activeBookings.length === 0 && (
            <div className="operator-inline-empty">
              No active bookings at the moment.
            </div>
          )}
        </div>
      </section>
    </>
  );

  const renderDepartures = () => (
    <>
      <section className="operator-page-heading">
        <div>
          <span className="operator-eyebrow">
            Departure desk
          </span>
          <h1>Departures</h1>
          <p>
            Monitor company trips and update their operational
            status.
          </p>
        </div>

        <button
          type="button"
          className="operator-refresh-button"
          onClick={() => loadOperations(true)}
          disabled={refreshing}
        >
          <RefreshCw
            size={17}
            className={refreshing ? 'operator-spin' : ''}
          />
          Refresh
        </button>
      </section>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">
              Trip control
            </span>
            <h2>{upcomingTrips.length} operational trips</h2>
          </div>
        </div>

        <div className="operator-trip-grid operator-trip-grid-large">
          {upcomingTrips.map((trip) => (
            <TripCard
              key={trip.id}
              trip={trip}
              onStatusChange={handleStatusChange}
              updating={updatingTrip === trip.id}
            />
          ))}

          {upcomingTrips.length === 0 && (
            <div className="operator-inline-empty">
              No departures are currently available.
            </div>
          )}
        </div>
      </section>
    </>
  );

  const renderDrivers = () => (
    <>
      <section className="operator-page-heading">
        <div>
          <span className="operator-eyebrow">
            {DRIVER_LABEL} desk
          </span>
          <h1>{DRIVERS_LABEL}</h1>
          <p>
            View company drivers and their current booking
            workload.
          </p>
        </div>
      </section>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">
              Company fleet
            </span>
            <h2>{drivers.length} drivers</h2>
          </div>
        </div>

        <div className="operator-driver-grid">
          {drivers.map((driver) => {
            const driverBookings = activeBookings.filter(
              (booking) =>
                String(booking.driver_id) ===
                  String(driver.id) ||
                getBookingDriver(booking) === driver.name
            );

            const driverName =
              driver.name ||
              driver.username ||
              'Unnamed driver';

            return (
              <article
                key={driver.id}
                className="operator-driver-card"
              >
                <div className="operator-driver-avatar">
                  {driverName.charAt(0).toUpperCase()}
                </div>

                <div className="operator-driver-info">
                  <span>{DRIVER_LABEL}</span>
                  <h3>{driverName}</h3>

                  {driver.bus_number && (
                    <small>Bus {driver.bus_number}</small>
                  )}
                </div>

                <div className="operator-driver-activity">
                  <strong>{driverBookings.length}</strong>
                  <span>active bookings</span>
                </div>
              </article>
            );
          })}

          {drivers.length === 0 && (
            <div className="operator-inline-empty">
              No drivers are available for this company.
            </div>
          )}
        </div>
      </section>
    </>
  );

  const renderCapacity = () => (
    <>
      <section className="operator-page-heading">
        <div>
          <span className="operator-eyebrow">
            Capacity desk
          </span>
          <h1>Capacity</h1>
          <p>
            Monitor passenger demand across upcoming
            departures.
          </p>
        </div>
      </section>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">
              Seat utilization
            </span>
            <h2>Upcoming trip capacity</h2>
          </div>
        </div>

        <div className="operator-capacity-list">
          {upcomingTrips.map((trip) => {
            const tripBookings = activeBookings.filter(
              (booking) =>
                String(booking.trip_id) === String(trip.id)
            );

            const bookedSeats = bookedSeatsOf(
              trip,
              tripBookings.reduce(
                (total, booking) =>
                  total +
                  Number(getBookingSeats(booking) || 0),
                0
              )
            );

            const capacity = Number(trip.capacity || 0);

            const percentage =
              capacity > 0
                ? Math.min(
                    100,
                    (bookedSeats / capacity) * 100
                  )
                : 0;

            return (
              <article
                key={trip.id}
                className="operator-capacity-card"
              >
                <div className="operator-capacity-heading">
                  <div>
                    <span>{getTripRoute(trip)}</span>
                    <strong>
                      {bookedSeats} / {capacity || '—'} seats
                    </strong>
                  </div>

                  <StatusBadge status={trip.status} />
                </div>

                <div className="operator-capacity-track">
                  <div
                    className="operator-capacity-fill"
                    style={{
                      width: `${percentage}%`,
                    }}
                  />
                </div>

                <span className="operator-capacity-bus">
                  {trip.bus
                    ? `Bus ${trip.driver_bus_number}${trip.bus_plate ? ` · ${trip.bus_plate}` : ''} · ${trip.vehicle_label}`
                    : 'No bus assigned'}
                </span>
                <TripBusPicker
                  trip={trip}
                  buses={buses}
                  onSaved={(updated) =>
                    updated && setTrips((cur) =>
                      cur.map((t) => (t.id === trip.id ? { ...t, ...updated } : t))
                    )
                  }
                />

                <TripSeats trip={trip} />

                <TripSeatDesk
                  trip={trip}
                  onDone={() => loadOperations(true)}
                />

                <div className="operator-capacity-footer">
                  <span>
                    {formatShortDate(trip.departure_at)}
                  </span>
                  <span>
                    {Math.round(percentage)}% booked
                  </span>
                </div>
              </article>
            );
          })}

          {upcomingTrips.length === 0 && (
            <div className="operator-inline-empty">
              No capacity data is available.
            </div>
          )}
        </div>
      </section>
    </>
  );

  const renderOperations = () => (
    <>
      <section className="operator-page-heading">
        <div>
          <span className="operator-eyebrow">
            Operations
          </span>
          <h1>Operational monitor</h1>
          <p>
            Review issues and activity that need operator
            attention.
          </p>
        </div>

        <button
          type="button"
          className="operator-refresh-button"
          onClick={() => loadOperations(true)}
          disabled={refreshing}
        >
          <RefreshCw
            size={17}
            className={refreshing ? 'operator-spin' : ''}
          />
          Refresh
        </button>
      </section>

      <section className="operator-alert-grid">
        <article className="operator-alert-card">
          <div className="operator-alert-icon">
            <AlertCircle size={20} />
          </div>

          <div>
            <span>Unassigned bookings</span>
            <strong>{unassignedBookings.length}</strong>
            <p>
              Active bookings waiting for driver assignment.
            </p>
          </div>
        </article>

        <article className="operator-alert-card">
          <div className="operator-alert-icon">
            <AlertCircle size={20} />
          </div>

          <div>
            <span>Needs intervention</span>
            <strong>{interventionItems.length}</strong>
            <p>
              Active incidents and overdue departures to review.
            </p>
          </div>
        </article>

        <article className={`operator-alert-card ${error ? '' : 'operator-alert-good'}`}>
          <div className="operator-alert-icon">
            {error ? <AlertCircle size={20} /> : <CheckCircle2 size={20} />}
          </div>

          <div>
            <span>Automated monitoring</span>
            <strong>{error ? 'Attention required' : refreshing ? 'Refreshing' : 'Active'}</strong>
            <p>
              Updates every 30 seconds; load failures are shown above.
            </p>
          </div>
        </article>

        <article className="operator-alert-card">
          <div className="operator-alert-icon">
            <Bus size={20} />
          </div>

          <div>
            <span>Boarding</span>
            <strong>{boardingTrips.length}</strong>
            <p>Trips currently marked as boarding.</p>
          </div>
        </article>
      </section>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">Action required</span>
            <h2>Exceptions needing intervention</h2>
          </div>
        </div>

        {interventionItems.length ? (
          <div className="operator-new-bookings">
            {interventionItems.map((item) => (
              <article className="operator-booking-alert" key={item.key}>
                <div className="operator-booking-alert-icon">
                  <AlertCircle size={19} />
                </div>
                <div className="operator-booking-alert-content">
                  <div className="operator-booking-alert-heading">
                    <div>
                      <span className="operator-eyebrow">{item.label}</span>
                      <h3>{item.title}</h3>
                    </div>
                  </div>
                  <p>{item.detail}</p>
                </div>
                <button
                  type="button"
                  className="operator-primary-button"
                  onClick={() => setActiveSection('departures')}
                >
                  {item.action || 'Manage trip'}
                  <ChevronRight size={16} />
                </button>
              </article>
            ))}
          </div>
        ) : (
          <div className="operator-clear-state">
            <div><CheckCircle2 size={23} /></div>
            <div>
              <strong>No operational exceptions need intervention</strong>
              <span>New incidents and overdue departures will appear here.</span>
            </div>
          </div>
        )}
      </section>

      <section className="operator-panel">
        <div className="operator-panel-heading">
          <div>
            <span className="operator-eyebrow">
              Live snapshot
            </span>
            <h2>Current operating position</h2>
          </div>
        </div>

        <div className="operator-operation-grid">
          <div>
            <span>Active bookings</span>
            <strong>{activeBookings.length}</strong>
          </div>

          <div>
            <span>Unassigned</span>
            <strong>{unassignedBookings.length}</strong>
          </div>

          <div>
            <span>Active trips</span>
            <strong>{activeTrips.length}</strong>
          </div>

          <div>
            <span>Boarding</span>
            <strong>{boardingTrips.length}</strong>
          </div>
        </div>
      </section>
    </>
  );

  // A failed first load must not render as an empty dashboard; once data has
  // arrived, a failed refresh keeps it on screen and shows the banner.
  const loadStatus = deriveStatus({ loading, error, hasData: dataLoadedAt > 0 });

  const renderSection = () => {
    if (!companyId) {
      return (
        <div className="operator-error-banner" role="alert">
          <AlertCircle size={18} />
          <span>Your operator account is not assigned to a company.</span>
        </div>
      );
    }

    if (loadStatus !== 'ready') {
      return (
        <AsyncPanel
          status={loadStatus}
          onRetry={() => loadOperations()}
          title="company operations"
          loadingText="Loading company operations…"
        />
      );
    }

    switch (activeSection) {
      case 'bookings':
        return renderBookings();

      case 'departures':
        return renderDepartures();

      case 'drivers':
        return renderDrivers();

      case 'capacity':
        return renderCapacity();

      case 'operations':
        return renderOperations();

      case 'queue':
        return <StageBoard />;

      case 'overview':
      default:
        return renderOverview();
    }
  };

  if (!activeSection) {
    return <Navigate to="/company-operator" replace />;
  }

  return (
    <>
      <OperatorShell
        user={user}
        companyName={
          user?.company_name ||
          user?.company?.name ||
          'Company Operations'
        }
        activeSection={activeSection}
        setActiveSection={setActiveSection}
        onLogout={logout}
      >
        {error && dataLoadedAt > 0 && (
          <div className="operator-error-banner" role="alert">
            <AlertCircle size={18} />
            <span>{error}</span>

            <button
              type="button"
              onClick={() => setError('')}
              aria-label="Dismiss error"
            >
              <X size={17} />
            </button>
          </div>
        )}

        {renderSection()}

      </OperatorShell>

      {assigningBooking && (
        <Modal
          labelledBy="operator-assignment-title"
          className="operator-modal"
          onClose={closeAssignment}
        >
            <div className="operator-modal-header">
              <div>
                <span className="operator-eyebrow">
                  {DRIVER_LABEL} assignment
                </span>
                <h2 id="operator-assignment-title">
                  Assign existing {DRIVER_LABEL.toLowerCase()}
                </h2>
              </div>
            </div>

            <div className="operator-modal-booking">
              <span>
                Booking #{getBookingId(assigningBooking)}
              </span>

              <strong>
                {getBookingRoute(assigningBooking)}
              </strong>

              <small>
                {getBookingSeats(assigningBooking)} seat
                {Number(
                  getBookingSeats(assigningBooking)
                ) === 1
                  ? ''
                  : 's'}
              </small>
            </div>

            <label
              className="operator-modal-label"
              htmlFor="operator-driver-select"
            >
              Select company driver
            </label>

            <select
              id="operator-driver-select"
              className="operator-driver-select"
              value={selectedDriver}
              onChange={(event) =>
                setSelectedDriver(event.target.value)
              }
              disabled={savingAssignment}
            >
              <option value="">Choose a driver</option>

              {drivers.map((driver) => (
                <option
                  key={driver.id}
                  value={driver.id}
                >
                  {driver.name ||
                    driver.username ||
                    `Driver ${driver.id}`}
                  {driver.bus_number
                    ? ` • Bus ${driver.bus_number}`
                    : ''}
                </option>
              ))}
            </select>

            <p className="operator-modal-note">
              Operators can assign existing company drivers.
              Driver accounts and driver records remain
              managed by the Company Manager.
            </p>

            {assigningBooking?.trip_id && (
              <div className="operator-modal-move">
                <label
                  className="operator-modal-label"
                  htmlFor="operator-move-select"
                >
                  Or move this booking to another bus
                </label>

                <input
                  type="search"
                  className="operator-driver-select"
                  value={moveSearch}
                  onChange={(event) => setMoveSearch(event.target.value)}
                  placeholder="Search trips by route, driver, bus or ID"
                  aria-label="Search trips to move booking"
                  disabled={movingBooking}
                />

                <select
                  id="operator-move-select"
                  className="operator-driver-select"
                  value={moveTarget}
                  onChange={(event) => setMoveTarget(event.target.value)}
                  disabled={movingBooking}
                >
                  <option value="">Choose a bus with free seats</option>
                  {getMoveTargets()
                    .filter(({ trip }) =>
                      [
                        trip.id,
                        getTripRoute(trip),
                        trip.driver_name || trip.driver?.name,
                        trip.driver_bus_number || trip.bus_number,
                      ].some((value) =>
                        String(value || '')
                          .toLowerCase()
                          .includes(moveSearch.trim().toLowerCase())
                      )
                    )
                    .map(({ trip, free }) => (
                      <option key={trip.id} value={trip.id}>
                        {`Trip #${trip.id} • ${getTripRoute(trip)} • ${new Date(
                          trip.departure_at
                        ).toLocaleString()} • ${
                          trip.driver_name || trip.driver?.name || 'No driver'
                        } • ${free} free`}
                      </option>
                    ))}
                </select>

                {moveError && (
                  <p className="operator-modal-note" role="alert">{moveError}</p>
                )}

                <button
                  type="button"
                  className="operator-secondary-button"
                  onClick={handleMoveBooking}
                  disabled={!moveTarget || movingBooking}
                >
                  {movingBooking ? 'Moving...' : 'Move booking'}
                </button>
              </div>
            )}

            <div className="operator-modal-actions">
              <button
                type="button"
                className="operator-secondary-button"
                onClick={closeAssignment}
                disabled={savingAssignment}
              >
                Cancel
              </button>

              <button
                type="button"
                className="operator-primary-button"
                onClick={handleAssignDriver}
                disabled={
                  !selectedDriver || savingAssignment
                }
              >
                {savingAssignment
                  ? 'Assigning...'
                  : 'Assign driver'}
              </button>
            </div>
        </Modal>
      )}
    </>
  );
}
