import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { Armchair, ArrowUpRight, Banknote, Bell, Bus, Check, CreditCard, MapPin, Package, Smartphone } from 'lucide-react';

import { apiRequest } from '../../api';
import { enablePush, pushPermission } from '../../utils/push';
import { useAuth } from '../../context/AuthContext';
import Modal from '../../components/ui/Modal';
import AsyncPanel from '../../components/ui/AsyncPanel';
import PayCountdown from '../../components/ui/PayCountdown';
import useAsyncData from '../../hooks/useAsyncData';
import { formatMoney as money } from '../../utils/money';
import { deriveStatus } from '../../utils/loadStatus';
import { createIntentKeys, withIdempotencyKey } from '../../utils/idempotency';
import { MAX_SEATS_PER_BOOKING, bookingClosedMessage, seatLimitMessage, shouldCheckPaymentStatus, paystackCheckoutUrl } from '../../utils/payment';
import { canOpenTripMap, isActiveBooking } from './liveMapUtils';
import WalletPayOption from './WalletPayOption';
import { walletPayErrorMessage } from '../../utils/wallet';
import AppShell from '../../components/layout/AppShell';
import Notice, { NoticeStack } from '../../components/ui/Notice';
import './PassengerHomeRedesign.css';
import './WalletPanels.css';
import './FleetPublic.css';
import PassengerLiveMap from './PassengerLiveMap';
import SeatMap from '../../components/SeatMap';
import FieldNote from '../../components/FieldNote';
import { checkPhone, checkPlace, PHONE_HINT } from '../../utils/inputRules';
import bookSeatImage from '../../assets/journeys/bookaseat.jpeg';
import deliveryImage from '../../assets/journeys/orderdelivery.jpeg';
import StatusIcon from '../../components/ui/StatusIcon';
import { statusGroup } from '../../utils/statusChip';
import bookBusImage from '../../assets/journeys/bookabus.jpeg';
import supermetroImage from '../../assets/companies/supermetro.jpeg';
import cityshuttleImage from '../../assets/companies/cityshuttle.jpeg';
import latemaImage from '../../assets/companies/latema.jpeg';

const date = (v) => v ? new Date(v).toLocaleString('en-KE',{dateStyle:'medium',timeStyle:'short'}) : 'Not scheduled';

function Shell({ children }) {
  return <AppShell>{children}</AppShell>;
}

function PaymentModal({
  booking,
  onClose,
  onPaid,
  onPaymentConfirmed,
  onCashReserved,
  onStarted,
}) {
  const [step, setStep] = useState('method');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [mpesaPhone, setMpesaPhone] = useState('');
  const { user } = useAuth();
  // Cash is off at launch (backend CASH_ENABLED); later only for proven riders.
  // The server enforces both, this only decides what to show.
  const cashEnabled = Boolean(user?.cash_enabled);
  const cashLocked = !user?.can_pay_cash;
  const cashLockedReason = 'For regular riders only: 30 trips, an integrity score of 95% or more and an account at least 60 days old.';

  // A 4xx means the server refused it: no payment is in flight. Not 409: that
  // one says a payment for this booking is already in progress.
  const refused = (e) => {
    if (e.status >= 400 && e.status < 500 && e.status !== 409) onStarted(false, booking.booking_id);
  };

  const [walletNonce, setWalletNonce] = useState(0);
  // A same-tick second click runs before `busy` re-renders; the ref stops it.
  const walletInFlight = useRef(false);

  const walletPay = async () => {
    if (walletInFlight.current) return;
    walletInFlight.current = true;
    setBusy(true); setError(''); onStarted(true);
    try {
      const res = await apiRequest(`/bookings/payments/${booking.booking_id}/wallet/`, {
        method: 'POST', silent: true,
      });
      onPaymentConfirmed({
        ...booking,
        status: res?.booking_status || 'confirmed',
        payment_status: 'confirmed',
        payment_method: 'wallet',
      });
    } catch (e) {
      refused(e);
      const m = walletPayErrorMessage(e);
      if (m.refreshBooking) {
        // The booking changed under us: show why and reload it, offer no more options.
        setMessage(m.text);
        setStep('stale');
        onPaid();
      } else {
        setError(m.text);
        if (m.refreshWallet) setWalletNonce((n) => n + 1);
      }
    } finally {
      walletInFlight.current = false;
      setBusy(false);
    }
  };

  const cash = async () => {
    setBusy(true);
    setError('');
    onStarted(true);
    try {
      await apiRequest(`/bookings/payments/${booking.booking_id}/cash/`, {
        method: 'POST',
      });
      setStep('cash-success');
      onPaid();
      onCashReserved({
        ...booking,
        status: 'pending',
        payment_method: 'cash',
        payment_status: 'pending',
      });
    } catch (e) {
      setError(e.message);
      refused(e);
      if (e?.status === 409) onPaid();
    } finally {
      setBusy(false);
    }
  };

  const mpesa = async (phoneNumber) => {
    setBusy(true); setError(''); onStarted(true);
    try {
      const data = await apiRequest(`/bookings/payments/${booking.booking_id}/mpesa/`, {
        method:'POST',
        body:{phone_number:phoneNumber}
      });
      setMessage(data.display_text || 'Check your phone and complete the M-PESA prompt.');
      setStep('mpesa-wait');
    } catch(e){
      if (shouldCheckPaymentStatus(e)) {
        // The prompt may still have been sent: check before starting another.
        setMessage('We could not confirm that the payment request went through. Check the payment status before you try again.');
        setStep('check-status');
      } else {
        setError(e.message);
        refused(e);
        if (e?.status === 409) onPaid();
      }
    } finally{setBusy(false)}
  };

  const card = async () => {
    setBusy(true); setError(''); onStarted(true);
    try {
      const data = await apiRequest(`/bookings/payments/${booking.booking_id}/paystack/`, {
        method:'POST', body:{callback_url:`${window.location.origin}/passenger/payment/${booking.booking_id}`}
      });
      window.location.href = paystackCheckoutUrl(data.authorization_url);
    } catch(e){
      if (shouldCheckPaymentStatus(e)) {
        setMessage('We could not confirm that the card checkout started. Check the payment status before you try again.');
        setStep('check-status');
      } else {
        setError(e.message);
        refused(e);
        if (e?.status === 409) onPaid();
      }
      setBusy(false);
    }
  };

  useEffect(() => {
    if (step !== 'mpesa-wait' && step !== 'check-status') return undefined;
    let active = true; let attempts = 0;
    const poll = async () => {
      attempts += 1;
      try {
        const status = await apiRequest(`/bookings/payments/${booking.booking_id}/status/`, { silent: true });
        if (!active) return;
        setError('');
        if (status.payment_status === 'confirmed') { onPaymentConfirmed(booking); return; }
        if (status.payment_status === 'failed') { setError('The M-PESA payment failed. You can try again.'); onStarted(false, booking.booking_id); setStep('method'); return; }
      } catch (error) {
        if (!active) return;
        setError(error.message || 'We could not check your M-PESA payment. Try again.');
      }
      if (active && attempts < 60) window.setTimeout(poll, 3000);
      else if (active) setMessage('Still waiting for Paystack. You can refresh the status or close this window and check your bookings.');
    };
    poll();
    return () => { active = false; };
  }, [step, booking.booking_id, onPaid, onPaymentConfirmed, onStarted]);

  // Read-only: after a timeout the charge may exist, so never start another.
  const checkStatus = async () => {
    setBusy(true); setError('');
    try {
      const data = await apiRequest(`/bookings/payments/${booking.booking_id}/status/`);
      if (data.payment_status === 'confirmed') onPaymentConfirmed(booking);
      else if (data.payment_status === 'failed') { setError('The payment did not go through. You can try again.'); setStep('method'); }
      else setMessage('No payment has been confirmed yet. If you completed one, wait a moment and check again.');
    } catch(e){setError(e.message)} finally{setBusy(false)}
  };

  const verify = async () => {
    setBusy(true); setError('');
    try { const data = await apiRequest(`/bookings/payments/${booking.booking_id}/verify/`, {method:'POST'}); if(data.payment_status==='confirmed'){onPaymentConfirmed(booking);} else setMessage(data.message || 'Payment is still pending.'); }
    catch(e){setError(e.message)} finally{setBusy(false)}
  };

  return <Modal labelledBy="pay-modal-title" onClose={onClose}>
    <p className="eyebrow">Booking {booking.booking_number}</p>
    <h2 id="pay-modal-title">{money(booking.total_amount)}</h2>
    {step !== 'stale' && <PayCountdown payBefore={booking.pay_before} />}
    {step!=='mpesa-number' && <p className="muted">Choose how you want to complete this trip.</p>}
    {error && (
      <NoticeStack>
        <Notice title="Payment issue" onClose={() => setError('')}>
          {error}
        </Notice>
      </NoticeStack>
    )}
    {step==='method' && <div className="stack" style={{marginTop:18}}>
      <button className="pay-option" onClick={()=>setStep('online')} disabled={busy}><div className="pay-icon"><CreditCard size={20} aria-hidden="true" /></div><div><strong>Pay online</strong><span>Choose M-PESA or Card securely through Paystack.</span></div></button>
      <WalletPayOption booking={booking} busy={busy} onPay={walletPay} reloadKey={walletNonce} />
      {cashEnabled && <button className="pay-option" onClick={cash} disabled={busy || cashLocked} aria-describedby="cash-note"><div className="pay-icon"><Banknote size={20} aria-hidden="true" /></div><div><strong>Pay cash on board</strong><span id="cash-note">{cashLocked ? cashLockedReason : 'Get your PIN now, track the bus, and pay the driver when you board.'}</span></div></button>}
    </div>}
    {step==='online' && <div className="stack" style={{marginTop:18}}>
      <button className="pay-option" onClick={()=>setStep('mpesa-number')} disabled={busy}><div className="pay-icon"><Smartphone size={20} aria-hidden="true" /></div><div><strong>M-PESA</strong><span>Choose which phone number will receive the payment prompt.</span></div></button>
      <button className="pay-option" onClick={card} disabled={busy}><div className="pay-icon"><CreditCard size={20} aria-hidden="true" /></div><div><strong>Card</strong><span>Secure Paystack checkout. Card authentication stays with Paystack.</span></div></button>
      <button className="btn btn-ghost" onClick={()=>setStep('method')}>← Back</button>
    </div>}
    {step==='mpesa-number' && <div style={{marginTop:10}}>
      <button
        className="pay-option"
        onClick={()=>mpesa('')}
        disabled={busy}
        type="button"
      >
        <div className="pay-icon"><Smartphone size={20} aria-hidden="true" /></div>
        <div>
          <strong>Pay with my number</strong>
          <span>Use the phone number saved on your CONNECT account.</span>
        </div>
      </button>

      <div style={{marginTop:10,padding:12,border:'1px solid #ddd',borderRadius:12}}>
        <strong>Pay with another number</strong>
        <p className="muted" style={{marginTop:6}}>
          Enter the M-PESA number you want to use.
        </p>

        <label htmlFor="mpesa-other-phone" style={{display:'block',marginTop:10,fontWeight:600}}>M-PESA phone number</label>
        <input
          id="mpesa-other-phone"
          type="tel"
          value={mpesaPhone}
          onChange={(e)=>setMpesaPhone(e.target.value)}
          placeholder="07XX XXX XXX"
          autoComplete="tel"
          inputMode="tel"
          maxLength={16}
          aria-label="M-PESA phone number"
          aria-describedby="mpesa-phone-note"
          aria-invalid={Boolean(mpesaPhone.trim() && checkPhone(mpesaPhone))}
          style={{
            display:'block',
            width:'100%',
            boxSizing:'border-box',
            padding:'12px',
            marginTop:10,
            border:'1px solid #aaa',
            borderRadius:8,
            background:'#fff',
            color:'#111',
            pointerEvents:'auto'
          }}
        />
        <FieldNote id="mpesa-phone-note" value={mpesaPhone} error={checkPhone(mpesaPhone)}
          hint={`The M-PESA prompt goes to this number. ${PHONE_HINT}`} />

        <button
          className="btn btn-primary"
          type="button"
          style={{width:'100%',marginTop:12}}
          disabled={busy || Boolean(checkPhone(mpesaPhone))}
          onClick={()=>mpesa(mpesaPhone.trim())}
        >
          {busy ? 'Starting…' : 'Proceed'}
        </button>
      </div>

      <button
        className="btn btn-ghost"
        type="button"
        onClick={()=>setStep('online')}
        disabled={busy}
        style={{marginTop:12}}
      >
        ← Back
      </button>
    </div>}

    {step==='mpesa-wait' && <div className="payment-status"><div className="payment-spinner"/><h3>Check your phone</h3><p className="muted">{message}</p><p className="mobile-note">Authorize the M-PESA prompt on the phone that received it.</p><button className="btn btn-secondary" onClick={verify} disabled={busy}>{busy?'Checking…':'Check payment status'}</button></div>}
    {step==='check-status' && <div className="payment-status"><h3>Check your payment</h3><p className="muted">{message}</p><button className="btn btn-secondary" onClick={checkStatus} disabled={busy}>{busy?'Checking…':'Check payment status'}</button></div>}
    {step==='stale' && <div className="payment-status" role="status"><h3>Booking updated</h3><p className="muted">{message}</p></div>}
    {step==='cash-success' && <div className="success">Seat held. Your boarding PIN is on your trip card now. Track the bus, then pay the driver in cash and show your PIN when you board.</div>}
  </Modal>;
}


function LiveTripModal({ booking, onClose }) {
  return (
    <PassengerLiveMap
      bookingId={booking.booking_id || booking.id}
      bookingDetails={booking}
      routeGeometry={booking.route_geometry}
      pickup={{
        latitude: booking.pickup_latitude,
        longitude: booking.pickup_longitude,
        name:
          booking.pickup_stage_name ||
          booking.pickup_location ||
          'Pickup stage',
      }}
      onBack={onClose}
    />
  );
}

const JOURNEY_MODES = ['seat'];

const toSearch = (j, initialStep) => {
  const p = new URLSearchParams();
  if (j.step && j.step !== initialStep) p.set('step', j.step);
  if (j.mode) p.set('mode', j.mode);
  if (j.company) p.set('company', j.company);
  if (j.route) p.set('route', j.route);
  const q = p.toString();
  return q ? `?${q}` : '';
};

const fromSearch = (search, initialStep) => {
  const p = new URLSearchParams(search);
  const digits = (v) => (/^\d+$/.test(v || '') ? v : '');
  const mode = p.get('mode');
  return {
    step: p.get('step') || initialStep,
    mode: JOURNEY_MODES.includes(mode) ? mode : '',
    company: digits(p.get('company')),
    route: digits(p.get('route')),
  };
};

const dayLabel = (key) =>
  new Date(`${key}T00:00:00`).toLocaleDateString('en-KE', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
  });

const isToday = (key) => {
  const now = new Date();
  return key === new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
};

// Minutes before departure at which booking closes, read from the server's own
// per-trip closing time; '' when the list has nothing to read it from.
const cutoffMinutes = (trips) => {
  const t = trips.find((x) => x.booking_closes_at && x.departure_at);
  if (!t) return null;
  const m = Math.round((new Date(t.departure_at) - new Date(t.booking_closes_at)) / 60000);
  return Number.isFinite(m) && m >= 0 ? m : null;
};

export default function PassengerDashboard({ initialJourneyStep = 'home' }) {
  const navigate = useNavigate();
  const location = useLocation();
  const urlJourney = fromSearch(location.search, initialJourneyStep);
  const [trips,setTrips]=useState([]);
  const [selectedDate, setSelectedDate] = useState(() => {
    const now = new Date();
    return new Date(now.getTime() - now.getTimezoneOffset() * 60000)
      .toISOString()
      .slice(0, 10);
  });
  const [nextTripDate,setNextTripDate]=useState(null),[tripsLoading,setTripsLoading]=useState(false);
  const [bookings,setBookings]=useState([]);
  const [bookingsError,setBookingsError]=useState(''),[bookingsLoaded,setBookingsLoaded]=useState(false);
  const [tripsError,setTripsError]=useState(''),[tripsReload,setTripsReload]=useState(0);
  const [trackingBooking,setTrackingBooking]=useState(null);
  const [company,setCompany]=useState(urlJourney.company),[route,setRoute]=useState(urlJourney.route);
  const companiesQ = useAsyncData(
    () => apiRequest('/companies/', { silent: true }).then((d) => (Array.isArray(d) ? d : [])),
  );
  const companies = companiesQ.data || [];
  const routesQ = useAsyncData(
    () => (company
      ? apiRequest(`/companies/${company}/routes/`, { silent: true }).then((d) => (Array.isArray(d) ? d : []))
      : Promise.resolve([])),
    [company],
  );
  const routes = routesQ.data || [];
  const [bookingTrip,setBookingTrip]=useState(null);
  const [pickedSeats,setPickedSeats]=useState([]),[seatMapKey,setSeatMapKey]=useState(0);
  // autoCount > 0: the passenger let us choose; the server picks random free seats.
  const [autoCount,setAutoCount]=useState(0);
  const seats=autoCount||pickedSeats.length;
  const [selectedStage,setSelectedStage]=useState(null);
  const [otherPickup,setOtherPickup]=useState('');
  const otherPickupError = checkPlace(otherPickup, 'the pickup location', { example: 'e.g. Shell Rongai or Galleria Mall' });
  const intentKeys = useRef(createIntentKeys());
  const [paymentBooking,setPaymentBooking]=useState(null),[loading,setLoading]=useState(false),[error,setError]=useState(''),[success,setSuccess]=useState('');

  // Page-load request: failure shows an inline Retry panel, not the toast.
  // Only bookings are read here; the wallet result was never used and its
  // failure used to wipe this list.
  const refresh = useCallback(async()=>{
    try {
      const bookingData = await apiRequest("/bookings/my/", { silent: true });
      setBookings(Array.isArray(bookingData) ? bookingData : []);
      setBookingsLoaded(true);
      setBookingsError('');
    } catch(e) {
      setBookingsError(e.message);
    }
  },[]);
  const bookingsStatus = deriveStatus({ loading: !bookingsError, error: bookingsError, hasData: bookingsLoaded });
  const handleBookingMapEntry = useCallback((booking = paymentBooking) => {
    const bookingId = booking?.booking_id ?? booking?.id;

    if (!bookingId) {
      setError('Your booking was saved, but its trip link is unavailable. Open My Trips to find it.');
      setPaymentBooking(null);
      return;
    }

    setPaymentBooking(null);
    // Leaving the map (back arrow or phone back) should land on the overview
    // with My trips, not on the booking step this payment came from.
    navigate('/passenger', { replace: true });
    navigate(`/passenger/map?booking=${encodeURIComponent(bookingId)}`, {
      state: { booking, backToOverview: true },
    });
  }, [navigate, paymentBooking]);

  // A booking made a moment ago but left before any payment was started is
  // abandoned: cancel it so its seats free up and it never shows as booked.
  // Once a payment is in flight it stays; the server expires it if unpaid.
  const sheet = useRef({ booking: null, started: false });
  useEffect(() => { sheet.current = { booking: paymentBooking, started: false }; }, [paymentBooking]);
  // A reply that lands after the sheet closed must not touch the next sheet.
  const markPaymentStarted = useCallback((started, bookingId) => {
    if (bookingId === undefined || sheet.current.booking?.booking_id === bookingId) sheet.current.started = started;
  }, []);
  const closePayment = useCallback(async () => {
    const { booking, started } = sheet.current;
    // Cleared now, so Back and Close together cancel only once.
    sheet.current = { booking: null, started: false };
    setPaymentBooking(null);
    if (booking?.fresh && !started) {
      try {
        await apiRequest(`/bookings/${booking.booking_id}/cancel/`, { method: 'POST', body: {} });
        setSuccess('Booking not finished, so nothing was booked. Your seats are free again.');
      } catch (e) {
        setError(`We could not release booking ${booking.booking_number}: ${e.message} Cancel it from My bookings.`);
      }
    }
    refresh();
  }, [refresh]);

  // Phone Back closes the payment sheet instead of leaving it open over the
  // previous step. The sheet gets its own history entry while it is open.
  const sheetOpen = Boolean(paymentBooking);
  useEffect(() => {
    if (!sheetOpen) return undefined;
    const close = closePayment;
    window.history.pushState({ ...window.history.state, paymentSheet: true }, '');
    window.addEventListener('popstate', close);
    return () => {
      window.removeEventListener('popstate', close);
      // Closed with its own button: drop the entry we added.
      if (window.history.state?.paymentSheet) window.history.back();
    };
  }, [sheetOpen, closePayment]);

  useEffect(()=>{refresh()},[refresh]);
  useEffect(() => {
    if (!company) {
      setTrips([]);
      return;
    }

    let active = true;
    setTrips([]);
    setNextTripDate(null);
    setTripsLoading(true);
    setTripsError('');
    setError('');

    const params = new URLSearchParams();
    if (route) params.set('route_id', route);
    if (selectedDate) params.set('date', selectedDate);
    const query = params.toString();
    apiRequest(`/companies/${company}/trips/${query ? `?${query}` : ''}`, { silent: true })
      .then(async (data) => {
        const list = Array.isArray(data) ? data : [];
        if (!active) return;
        setTrips(list);
        if (list.length || !route) return;
        // Nothing on this date: find the route's next departure so the
        // passenger has somewhere to go instead of a dead end.
        const all = await apiRequest(`/companies/${company}/trips/?route_id=${route}`, { silent: true });
        const now = Date.now();
        const next = (Array.isArray(all) ? all : [])
          .filter((t) => ['scheduled', 'boarding'].includes(String(t.status).toLowerCase())
            && new Date(t.departure_at).getTime() > now)
          .sort((a, b) => new Date(a.departure_at) - new Date(b.departure_at))[0];
        if (active && next) {
          const d = new Date(next.departure_at);
          setNextTripDate(new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10));
        }
      })
      .catch((error) => {
        if (active) setTripsError(error.message);
      })
      .finally(() => {
        if (active) setTripsLoading(false);
      });

    return () => {
      active = false;
    };
  }, [company, route, selectedDate, tripsReload]);

  // Cash bookings stay pending until the driver checks the PIN on board. Poll
  // so the trip card flips to boarded without a manual reload.
  const awaitingCash = bookings.some((b) => (
    b.payment_method === 'cash'
    && b.payment_status === 'pending'
    && !['cancelled', 'completed', 'no_show'].includes(String(b.status || '').toLowerCase())
  ));
  useEffect(() => {
    if (!awaitingCash) return undefined;
    const id = window.setInterval(() => {
      if (!document.hidden) refresh();
    }, 5000);
    return () => window.clearInterval(id);
  }, [awaitingCash, refresh]);

  const selectedRoute=useMemo(()=>routes.find(r=>String(r.id)===String(route)),[routes,route]);
  const firstStageId=(selectedRoute?.pickup_stages||[]).filter(st=>st.is_active!==false)[0]?.id;
  // The last stage is where the trip ends: riders get off there, nobody boards.
  const boardingStages=useMemo(()=>{
    const active=(selectedRoute?.pickup_stages||[]).filter(st=>st.is_active!==false);
    return active.length>1?active.slice(0,-1):active;
  },[selectedRoute]);
  const seatsLeft=(t)=>Math.max(0,(t.capacity||0)-(t.booked_seats||0));
  const canBookTrip=(t)=>t.booking_open!==false&&seatsLeft(t)>0&&(t.status==='scheduled'||(t.status==='boarding'&&selectedStage&&String(selectedStage.id)===String(firstStageId)));
  const tripButtonLabel=(t)=>{
    if(t.booking_open===false) return 'Booking closed';
    if(seatsLeft(t)<=0) return 'Fully booked';
    if(canBookTrip(t)) return 'Select trip';
    if(t.status==='boarding') return 'Boarding at first stage only';
    return 'Unavailable';
  };
  const startBooking=(trip)=>{setError('');setBookingTrip(trip);setPickedSeats([]);setAutoCount(0)};
  const createBooking=async()=>{
    const manualPickup = otherPickup.trim();

    if (!selectedStage && !manualPickup) {
      setError('Select a pickup stage or choose Other and enter your pickup location.');
      return;
    }
    if (!seats) {
      setError('Tap a free seat on the bus, or let us choose for you.');
      return;
    }

    setLoading(true);
    setError('');

    try {
      const body = {
        trip_id: bookingTrip.id,
        seats,
        ...(autoCount ? {} : { seat_numbers: pickedSeats }),
      };

      if (selectedStage) {
        body.pickup_stage_id = Number(selectedStage.id);
      } else {
        body.pickup_location = manualPickup;
      }

      // One key per intent: a retry after a dropped response must not create
      // a second pending booking; changing trip, seats or pickup starts a new one.
      const intent = `${bookingTrip.id}|${autoCount}|${[...pickedSeats].sort((a, b) => a - b).join(',')}|${selectedStage?.id ?? ''}|${manualPickup}`;
      const b = await apiRequest('/bookings/create/', {
        method: 'POST',
        body: withIdempotencyKey(body, intentKeys.current.keyFor(intent)),
        silent: true,
      });
      intentKeys.current.clear();

      // The stage stays chosen: closing the payment window before paying
      // returns to this same trip list, not back to picking a stage.
      setBookingTrip(null);
      await refresh();

      setPaymentBooking({
        ...b,
        booking_id: b.booking_id ?? b.id,
        booking_number: b.booking_number,
        total_amount: b.total_amount,
        fresh: true,
      });
    } catch(e) {
      setError(bookingClosedMessage(e) || seatLimitMessage(e) || e.message);
      // Someone took the seat first: show the fresh map and let them re-pick.
      if (e.data?.code === 'seat_taken') { setPickedSeats([]); setSeatMapKey((k) => k + 1); }
    } finally {
      setLoading(false);
    }
  };

  const [journeyStep, setJourneyStep] = useState(urlJourney.step);

  // "Pay now" from My bookings lands here as ?pay=<booking id>. Read it once:
  // the journey URL sync below rewrites the query string.
  const payRequest = useRef(new URLSearchParams(location.search).get('pay'));
  useEffect(() => {
    const id = payRequest.current;
    if (!id) return;
    const b = bookings.find((x) => String(x.booking_id) === id);
    if (!b) return;
    payRequest.current = null;
    setPaymentBooking({ ...b, booking_id: b.booking_id });
  }, [bookings]);
  const [journeyMode, setJourneyMode] = useState(urlJourney.mode);

  const locationRef = useRef(location);
  const baseIdx = useRef(window.history.state?.idx ?? 0);
  useEffect(() => { locationRef.current = location; });

  // Browser back/forward: restore the journey from the URL.
  useEffect(() => {
    const j = fromSearch(location.search, initialJourneyStep);
    setJourneyStep(j.step);
    setJourneyMode(j.mode);
    setCompany(j.company);
    setRoute(j.route);
  }, [location.pathname, location.search]);

  // Each journey step becomes a history entry.
  useEffect(() => {
    const target = toSearch(
      { step: journeyStep, mode: journeyMode, company, route },
      initialJourneyStep
    );
    const current = locationRef.current;
    if (target !== current.search) {
      navigate({ pathname: current.pathname, search: target });
    }
  }, [journeyStep, journeyMode, company, route]);

  const selectedCompany = useMemo(
    () => companies.find((c) => String(c.id) === String(company)),
    [companies, company]
  );

  const chooseJourney = (mode) => {
    setError('');
    setSuccess('');
    setJourneyMode(mode);
    setCompany('');
    setRoute('');
    setTrips([]);
    setSelectedStage(null);
    setOtherPickup('');
    setJourneyStep('companies');
  };

  const chooseCompany = (id) => {
    setError('');
    setCompany(String(id));
    setRoute('');
    setJourneyStep('routes');
  };

  const chooseRoute = (id) => {
    setError('');
    setRoute(String(id));
    setSelectedStage(null);
    setOtherPickup('');
    setTrips([]);
    setJourneyStep('stages');
  };

  const chooseStage = (stage) => {
    setError('');
    setSelectedStage(stage);
    setOtherPickup('');
    setJourneyStep('trips');
  };

  // The pickup stage lives only in memory: after a reload on the trips step
  // it is gone and booking would fail, so send the passenger to pick it again.
  useEffect(() => {
    if (journeyStep === 'trips' && route && !selectedStage && !otherPickup.trim()) {
      setJourneyStep('stages');
    }
  }, [journeyStep, route, selectedStage, otherPickup]);

  const goBack = () => {
    setError('');

    // A real history entry exists for the previous step: use it.
    if ((window.history.state?.idx ?? 0) > baseIdx.current) {
      navigate(-1);
      return;
    }

    if (journeyStep === 'companies') {
      setJourneyMode('');
      setCompany('');
      setRoute('');
        setTrips([]);
      setJourneyStep('home');
      return;
    }

    if (journeyStep === 'routes') {
      setCompany('');
      setRoute('');
        setTrips([]);
      setJourneyStep('companies');
      return;
    }

    if (journeyStep === 'trips') {
      setRoute('');
      setTrips([]);
      setJourneyStep('routes');
    }
  };

  const [alerts, setAlerts] = useState(pushPermission);
  const [alertsBusy, setAlertsBusy] = useState(false);

  useEffect(() => {
    // Already allowed on this phone: keep the server's copy current, no prompt.
    if (pushPermission() === 'granted') enablePush().catch(() => {});
  }, []);

  const turnOnAlerts = async () => {
    setAlertsBusy(true);
    try {
      await enablePush({ ask: true });
    } catch {
      setError('Bus alerts could not be turned on. Check your connection and try again.');
    } finally {
      setAlerts(pushPermission());
      setAlertsBusy(false);
    }
  };

  return <Shell>
    <div className="passenger-experience">

      <NoticeStack>
        {error && (
          <Notice title="Something went wrong" onClose={() => setError('')}>
            {error}
          </Notice>
        )}

        {success && (
          <Notice kind="success" title="Done" autoHideMs={8000} onClose={() => setSuccess('')}>
            {success}
          </Notice>
        )}
      </NoticeStack>

      {/* =====================================================
          STEP 1 — PASSENGER HOME
          ===================================================== */}

      {journeyStep === 'home' && (
        <section className="passenger-home">
          <div className="passenger-welcome">
            <div>
              <span className="glass-eyebrow">CONNECT matatu booking</span>
              <h1>Where are you<br />going today?</h1>
              <p>
                Choose how you want to travel and we'll guide you
                through the journey.
              </p>
            </div>

          </div>

          {(alerts === 'default' || alerts === 'denied') && (
            <div className="bus-alerts" role="status">
              <Bell size={18} aria-hidden="true" />
              <p>
                {alerts === 'denied'
                  ? 'Bus alerts are blocked for CONNECT. Allow notifications for this app in your phone settings.'
                  : 'Get a phone alert when your bus leaves and when it passes the stage before yours, even with CONNECT closed.'}
              </p>
              {alerts === 'default' && (
                <button type="button" onClick={turnOnAlerts} disabled={alertsBusy}>
                  {alertsBusy ? 'Turning on...' : 'Turn on bus alerts'}
                </button>
              )}
            </div>
          )}

          <div className="journey-choice-grid">

            <button
              type="button"
              className="journey-choice"
              onClick={() => chooseJourney('seat')}
            >
              <div className="journey-choice-image journey-seat-image" style={{ backgroundImage: `url(${bookSeatImage})` }}>
                <div className="journey-image-overlay" />
                <span className="journey-icon"><Armchair size={18} aria-hidden="true" /></span>
              </div>

              <div className="journey-choice-content">
                <h2>Book a seat</h2>
                <p>
                  Find an available departure and reserve your seat
                  quickly.
                </p>
                <span className="journey-arrow">Find a trip</span>
              </div>
            </button>

            <button
              type="button"
              className="journey-choice"
              onClick={() => navigate('/passenger/delivery')}
            >
              <div className="journey-choice-image journey-travel-image" style={{ backgroundImage: `url(${deliveryImage})` }}>
                <div className="journey-image-overlay" />
                <span className="journey-icon"><Package size={18} aria-hidden="true" /></span>
              </div>

              <div className="journey-choice-content">
                <h2>Send a parcel</h2>
                <p>
                  Send a parcel safely through the CONNECT transport network.
                </p>
                <span className="journey-arrow">Send a parcel</span>
              </div>
            </button>

            <button
              type="button"
              className="journey-choice"
              onClick={() => navigate('/passenger/charter')}
            >
              <div className="journey-choice-image journey-bus-image" style={{ backgroundImage: `url(${bookBusImage})` }}>
                <div className="journey-image-overlay" />
                <span className="journey-icon"><Bus size={18} aria-hidden="true" /></span>
              </div>

              <div className="journey-choice-content">
                <h2>Hire a bus</h2>
                <p>
                  Reserve a whole bus for groups, events and private travel.
                </p>
                <span className="journey-arrow">Request a bus</span>
              </div>
            </button>

          </div>

          <section
            className="journey-section"
            style={{ marginTop: 28 }}
          >
            <div className="journey-heading">
              <span className="glass-eyebrow">My trips</span>
              <h2>Upcoming and active bookings</h2>
              <p>
                View your confirmed trips and track an assigned bus when live
                location is available.
              </p>
            </div>

            {bookingsStatus !== 'ready' ? (
              <AsyncPanel status={bookingsStatus} title="your trips" loadingText="Loading your trips…" onRetry={() => { setBookingsError(''); refresh(); }} />
            ) : !bookings.some(isActiveBooking) ? (
              <div className="glass-empty">
                <span>No upcoming trips. Choose Book a seat above to find one.</span>
              </div>
                ) : (
                  <div className="modern-trip-list">
                {bookings
                  .filter(isActiveBooking)
                  .slice(0, 5)
                  .map((b) => (
                    <article
                      className="modern-trip-card"
                      key={b.booking_id}
                    >
                      <div className="trip-time-block">
                        <span>Trip</span>
                        <strong>{b.booking_number}</strong>
                        <small>{date(b.departure_at)}</small>
                        {b.verification_pin && (
                          <small>
                            Boarding PIN{' '}
                            <strong style={{ letterSpacing: '0.2em', fontSize: '1.4em' }}>
                              {b.verification_pin}
                            </strong>
                          </small>
                        )}
                      </div>

                      <div className="trip-route-visual">
                        <div className="trip-route-line">
                          <span />
                          <i />
                          <span />
                        </div>

                        <div>
                          <strong>
                            {b.route_name || 'Transport route'}
                          </strong>
                          <p>
                            {b.company_name || 'Transport company'}
                          </p>
                        </div>
                      </div>

                      <div className="trip-info">
                        <span>
                          <Bus size={14} aria-hidden="true" /> {b.driver_bus_number || 'Bus pending'}
                        </span>
                        <span>
                          <MapPin size={14} aria-hidden="true" /> {b.pickup_stage_name || b.pickup_location || 'Pickup pending'}
                        </span>
                        <span className="passenger-status" data-status={statusGroup(b.status)}>
                          <StatusIcon group={statusGroup(b.status)} />
                          {b.status}
                        </span>
                      </div>

                      <div className="trip-action">
                        <strong>{money(b.total_amount)}</strong>

                        {canOpenTripMap(b) ? (
                          <button
                            type="button"
                            className="glass-primary-button"
                            onClick={() =>
                              navigate(
                                `/passenger/map?booking=${encodeURIComponent(
                                  b.booking_id || b.id
                                )}`,
                                { state: { backToOverview: true } }
                              )
                            }
                          >
                            Open map
                          </button>
                        ) : (
                          <span className="trip-status-label">
                            {['cancelled', 'completed', 'no_show'].includes(
                              String(b.status || '').toLowerCase()
                            )
                              ? ({
                                  cancelled: 'Booking cancelled',
                                  completed: 'Booking completed',
                                  no_show: 'No-show',
                                }[String(b.status).toLowerCase()])
                              : ['completed', 'cancelled'].includes(
                                  String(b.trip_status || '').toLowerCase()
                                )
                                ? ({
                                    completed: 'Trip completed',
                                    cancelled: 'Trip cancelled',
                                  }[String(b.trip_status).toLowerCase()])
                                : String(b.status || '').toLowerCase() !== 'confirmed'
                                  ? 'Waiting for payment'
                                  : !b.trip_status
                                    ? 'Trip status unavailable'
                                    : ['boarding', 'departed'].includes(
                                        String(b.trip_status).toLowerCase()
                                      ) && !b.driver_id
                                      ? 'Driver pending'
                                      : 'Trip scheduled'}
                          </span>
                        )}
                      </div>
                    </article>
                  ))}
              </div>
            )}
          </section>

        </section>
      )}

      {/* =====================================================
          STEP 2 — TRANSPORT COMPANIES
          ===================================================== */}

      {journeyStep === 'companies' && (
        <section className="journey-section">

          <div className="journey-heading">
            <button type="button" className="journey-back" onClick={goBack}>
              ← Back
            </button>

            <span className="glass-eyebrow">
              Book a seat
            </span>

            <h1>Choose your transport company</h1>

            <p>
              Select a company to explore its available routes and
              scheduled departures.
            </p>
          </div>

          <div className="company-card-grid">
            {companies.map((c, index) => (
              <button
                type="button"
                className="company-glass-card"
                key={c.id}
                onClick={() => chooseCompany(c.id)}
              >
                <div
                  className={`company-image company-image-${index % 3}`}
                  style={{
                    backgroundImage: `url(${
                      c.name?.toLowerCase().includes('supermetro')
                        ? supermetroImage
                        : c.name?.toLowerCase().includes('city')
                          ? cityshuttleImage
                          : c.name?.toLowerCase().includes('latema')
                            ? latemaImage
                            : supermetroImage
                    })`,
                  }}
                >
                  <div className="company-image-shade" />
                  <div className="company-bus-mark"><Bus size={18} aria-hidden="true" /></div>
                                  </div>

                <div className="company-card-content">
                  <div>
                    <span className="company-kicker">Transport company</span>
                    <h2>{c.name}</h2>
                  </div>

                  <span className="company-card-arrow"><ArrowUpRight size={16} aria-hidden="true" /></span>
                </div>

                <div className="company-card-footer">
                  <span>View routes</span>
                </div>
              </button>
            ))}
          </div>

          {companiesQ.status !== 'ready' ? (
            <AsyncPanel status={companiesQ.status} title="transport companies" loadingText="Loading transport companies…" onRetry={companiesQ.reload} />
          ) : !companies.length && (
            <div className="glass-empty">
              <span>No transport companies are available yet.</span>
            </div>
          )}
        </section>
      )}

      {/* =====================================================
          STEP 3 — ROUTES
          ===================================================== */}

      {journeyStep === 'routes' && (
        <section className="journey-section">

          <div className="journey-heading">
            <button type="button" className="journey-back" onClick={goBack}>
              ← Companies
            </button>

            <span className="glass-eyebrow">
              {selectedCompany?.name || 'Transport company'}
            </span>

            <h1>Where would you like to go?</h1>

            <p>
              Choose a route to see its available departures.
            </p>
          </div>

          <div className="selected-company-strip">
            <div className="selected-company-icon"><Bus size={20} aria-hidden="true" /></div>
            <div>
              <span>Selected company</span>
              <strong>{selectedCompany?.name || 'Transport company'}</strong>
            </div>
          </div>

          <div className="route-list">
            {routes.map((r) => (
              <button
                type="button"
                className="route-glass-card"
                key={r.id}
                onClick={() => chooseRoute(r.id)}
              >
                <div className="route-point">
                  <span className="route-dot" />
                  <strong>{r.origin || 'Origin'}</strong>
                </div>

                <div className="route-line">
                  <span />
                  <span />
                  <span />
                </div>

                <div className="route-point route-destination">
                  <span className="route-dot" />
                  <strong>{r.destination || r.name || 'Destination'}</strong>
                </div>

                <div className="route-price">
                  <span>From</span>
                  <strong>{money(r.price)}</strong>
                </div>

                <span className="route-arrow">→</span>
              </button>
            ))}
          </div>

          {routesQ.status !== 'ready' ? (
            <AsyncPanel status={routesQ.status} title="routes" loadingText="Loading routes…" onRetry={routesQ.reload} />
          ) : !routes.length && (
            <div className="glass-empty">
              <span>No routes are currently available for this company.</span>
            </div>
          )}
        </section>
      )}

      {/* =====================================================
          STEP 4 — AVAILABLE TRIPS
          ===================================================== */}

      {journeyStep === 'stages' && (
  <section className="journey-section pickup-stage-page">

    <div className="pickup-stage-topbar">
      <button
        type="button"
        className="journey-back"
        onClick={() => setJourneyStep('routes')}
      >
        ← Back to routes
      </button>

      <span className="glass-eyebrow">Step 3 of 4</span>
    </div>

    <div className="pickup-stage-heading">
      <div>
        <span className="pickup-stage-kicker">Pickup location</span>
        <h1>Where will you board?</h1>
        <p>
          Choose a pickup stage along your journey. We'll use this location
          to help you board the right vehicle.
        </p>
      </div>

      <div className="pickup-route-pill">
        <span>Route</span>
        <strong>
          {selectedRoute?.start_point || selectedRoute?.origin || 'Origin'}
          <b>→</b>
          {selectedRoute?.end_point || selectedRoute?.destination || 'Destination'}
        </strong>
      </div>
    </div>

    <div className="pickup-stage-card">
      <div className="pickup-stage-card-header">
        <div>
          <span className="pickup-stage-label">Available stages</span>
          <h2>Select your boarding point</h2>
        </div>

        <span className="pickup-stage-count">
          {boardingStages.length} stages
        </span>
      </div>

      <div className="pickup-stage-grid">
        {boardingStages.map((stage, index) => (
            <button
              key={stage.id}
              type="button"
              className={`pickup-stage-option ${
                selectedStage?.id === stage.id ? 'selected' : ''
              }`}
              onClick={() => chooseStage(stage)}
            >
              <span className="pickup-stage-number">
                {String(index + 1).padStart(2, '0')}
              </span>

              <span className="pickup-stage-icon"><MapPin size={18} aria-hidden="true" /></span>

              <span className="pickup-stage-info">
                <strong>{stage.name}</strong>
                <small>{index === 0 ? 'Boarding point · book at the stage' : 'Pickup stage'}</small>
              </span>

              <span className="pickup-stage-arrow">→</span>
            </button>
          ))}
      </div>

      {(selectedRoute?.pickup_stages || []).length === 0 && (
        <div className="pickup-stage-empty">
          <span className="pickup-stage-empty-icon"><MapPin size={22} aria-hidden="true" /></span>
          <strong>No mapped pickup stages yet</strong>
          <p>
            You can enter another pickup location below.
          </p>
        </div>
      )}
    </div>

    <div className={`pickup-other-card ${otherPickup ? 'active' : ''}`}>
      <div className="pickup-other-icon">＋</div>

      <div className="pickup-other-content">
        <span className="pickup-stage-label">Custom pickup</span>
        <h2>Can't find your stage?</h2>
        <p>Enter another pickup location along the route.</p>

        <div className="pickup-other-form">
          <input
            id="other-pickup"
            aria-label="Other pickup location"
            type="text"
            value={otherPickup}
            onChange={(e) => {
              setOtherPickup(e.target.value);
              setSelectedStage(null);
            }}
            placeholder="e.g. Shell Rongai"
            maxLength={100}
            aria-label="Custom pickup location"
            aria-describedby="other-pickup-note"
            aria-invalid={Boolean(otherPickup.trim() && otherPickupError)}
          />

          <button
            type="button"
            className="btn btn-primary"
            disabled={Boolean(otherPickupError)}
            onClick={() => setJourneyStep('trips')}
          >
            Continue
          </button>
        </div>
        <FieldNote id="other-pickup-note" value={otherPickup} error={otherPickupError}
          hint="A landmark on this route the driver can stop at: a petrol station, building or junction." />
      </div>
    </div>

    <div className="pickup-stage-help">
      <span><Check size={16} aria-hidden="true" /></span>
      <p>
        Select a recognized stage whenever possible for a smoother boarding
        experience.
      </p>
    </div>

  </section>
)}

{journeyStep === 'trips' && (
        <section className="journey-section">

          <div className="journey-heading">
            <button type="button" className="journey-back" onClick={goBack}>
              ← Routes
            </button>

            <span className="glass-eyebrow">
              Available departures
            </span>

            <h1>{selectedRoute?.name || 'Available trips'}</h1>

            <p>
              Select a scheduled departure that works for you.
            </p>
          </div>

          <div className="trip-summary-glass">
            <div>
              <span>{selectedCompany?.name || 'Transport company'}</span>
              <strong>
                {selectedRoute?.origin || 'Origin'}
                <b>→</b>
                {selectedRoute?.destination || 'Destination'}
              </strong>
            </div>

            <div className="trip-summary-price">
              <span>Fare</span>
              <strong>{money(selectedRoute?.price)}</strong>
            </div>
          </div>

          <label className="field">
            Departure date
            <input
              type="date"
              value={selectedDate}
              onChange={(event) => {
                if (event.target.value) setSelectedDate(event.target.value);
              }}
            />
          </label>

          <div className="modern-trip-list">
            {tripsError ? (
              <AsyncPanel status="error" title="departures" onRetry={() => setTripsReload((n) => n + 1)} />
            ) : tripsLoading && !trips.length ? (
              <div className="glass-empty" role="status">Loading departures…</div>
            ) : !trips.length ? (
              <div className="glass-empty">
                <strong>No departures on {dayLabel(selectedDate)}</strong>
                {isToday(selectedDate) && (
                  <span>Booking for a trip closes shortly before it leaves, so a bus about to depart is not listed.</span>
                )}
                {nextTripDate ? (
                  <>
                    <span>The next departure on this route is on {dayLabel(nextTripDate)}.</span>
                    <button type="button" className="glass-empty-action" onClick={() => setSelectedDate(nextTripDate)}>
                      Show {dayLabel(nextTripDate)}
                    </button>
                  </>
                ) : (
                  <>
                    <span>This route has no upcoming departures yet. Another route or company may have one.</span>
                    <button type="button" className="glass-empty-action" onClick={() => setJourneyStep('routes')}>
                      Choose another route
                    </button>
                  </>
                )}
              </div>
            ) : (
              <>
              {isToday(selectedDate) && (
                <p className="muted">
                  {cutoffMinutes(trips) != null
                    ? `Booking closes ${cutoffMinutes(trips)} minutes before departure, so a bus about to leave is not listed.`
                    : 'Booking closes shortly before departure, so a bus about to leave is not listed.'}
                </p>
              )}
              {trips.map((t) => (
                <article className="modern-trip-card" key={t.id}>

                  <div className="trip-time-block">
                    <span>Departure</span>
                    <strong>
                      {new Date(t.departure_at).toLocaleTimeString(
                        'en-KE',
                        { hour: '2-digit', minute: '2-digit' }
                      )}
                    </strong>
                    <small>
                      {new Date(t.departure_at).toLocaleDateString(
                        'en-KE',
                        { day: 'numeric', month: 'short' }
                      )}
                    </small>
                  </div>

                  <div className="trip-route-visual">
                    <div className="trip-route-line">
                      <span />
                      <i />
                      <span />
                    </div>

                    <div>
                      <strong>{t.route_details?.name || selectedRoute?.name}</strong>
                      <p>{t.company_name || selectedCompany?.name}</p>
                    </div>
                  </div>

                  <div className="trip-info">
                    <span>
                      <Bus size={14} aria-hidden="true" />{' '}
                      {(t.fleet_number || t.driver_bus_number)
                        ? <strong className="fleet-badge">{t.fleet_number || t.driver_bus_number}</strong>
                        : 'Bus pending'}
                    </span>
                    <span>
                      <Armchair size={14} aria-hidden="true" /> {seatsLeft(t)} of {t.capacity || 0} seats left
                    </span>
                    <span className="passenger-status" data-status={statusGroup(t.status)}>
                      <StatusIcon group={statusGroup(t.status)} />
                      {t.status}
                    </span>
                  </div>

                  <div className="trip-action">
                    <strong>{money(t.route_details?.price)}</strong>
                    <button
                      type="button"
                      className="glass-primary-button"
                      disabled={!canBookTrip(t)}
                      title={t.status === 'boarding' && !canBookTrip(t) ? 'Boarding has started: only the first stage can be booked' : undefined}
                      onClick={() => startBooking(t)}
                    >
                      {tripButtonLabel(t)}
                    </button>
                  </div>

                </article>
              ))}
              </>
            )}
          </div>
        </section>
      )}

      {/* =====================================================
          BOOKING MODAL
          ===================================================== */}

      {bookingTrip && (
          <Modal
            labelledBy="booking-modal-title"
            className="modern-booking-modal"
            onClose={() => setBookingTrip(null)}
          >
            <div className="booking-modal-scroll">
            <span className="glass-eyebrow">Confirm your journey</span>

            <h2 id="booking-modal-title">{bookingTrip.route_details?.name}</h2>

            <p className="muted">
              {date(bookingTrip.departure_at)}
              {' • '}
              {bookingTrip.driver_name || 'Driver pending'}
            </p>

            <div className="booking-modal-glass-summary">
              <div>
                <span>Fare</span>
                <strong>
                  {money(bookingTrip.route_details?.price)}
                </strong>
              </div>

              <div>
                <span>Bus</span>
                <strong>
                  {bookingTrip.driver_bus_number || 'Pending'}
                </strong>
              </div>
            </div>

            <div className="booking-modal-rows">
              <div className="booking-seat-row">
                <span>Boarding at</span>
                <strong>{selectedStage?.name || otherPickup.trim() || 'Choose a pickup stage'}</strong>
              </div>
            </div>

            {/* In the scrolling part: a 51-seat coach is taller than a phone,
                and the footer below must keep Book on screen. */}
            <SeatMap
              tripId={bookingTrip.id}
              mode="pick"
              selected={pickedSeats}
              onChange={(next) => { setAutoCount(0); setPickedSeats(next); }}
              max={Math.min(MAX_SEATS_PER_BOOKING, seatsLeft(bookingTrip))}
              refreshKey={seatMapKey}
            />
            </div>

            <div className="booking-modal-footer">
              <div className="booking-seat-pick">
                <div className="booking-seat-mode" role="radiogroup" aria-label="How to choose seats">
                  <button type="button" role="radio" aria-checked={!autoCount}
                    onClick={() => setAutoCount(0)}>I'll pick my seats</button>
                  <button type="button" role="radio" aria-checked={!!autoCount}
                    disabled={seatsLeft(bookingTrip) < 1}
                    onClick={() => { setPickedSeats([]); setAutoCount(autoCount || 1); }}>Choose for me</button>
                </div>
                {autoCount ? (
                  <div className="booking-seat-row">
                    <span>How many seats?</span>
                    <span className="booking-seat-count">
                      <button type="button" aria-label="One seat fewer" disabled={autoCount <= 1}
                        onClick={() => setAutoCount(autoCount - 1)}>−</button>
                      <strong aria-live="polite">{autoCount}</strong>
                      <button type="button" aria-label="One seat more"
                        disabled={autoCount >= Math.min(MAX_SEATS_PER_BOOKING, seatsLeft(bookingTrip))}
                        onClick={() => setAutoCount(autoCount + 1)}>+</button>
                    </span>
                  </div>
                ) : (
                  <div className="booking-seat-row">
                    <span>Choose your seat{seats === 1 ? '' : 's'}</span>
                    <strong aria-live="polite">
                      {seats ? `Seat${seats === 1 ? '' : 's'} ${[...pickedSeats].sort((a, b) => a - b).join(', ')}` : 'Tap a free seat'}
                    </strong>
                  </div>
                )}
                {autoCount ? (
                  <p className="booking-seat-note">Free seats are picked at random when you book. Your seat numbers show on your ticket.</p>
                ) : null}
              </div>
              {Number(seats) >= MAX_SEATS_PER_BOOKING && (
                <p className="muted">You can book up to {MAX_SEATS_PER_BOOKING} seats at a time.</p>
              )}

              <div className="booking-total-glass">
                <span>Total journey cost</span>
                <strong>
                  {money(
                    Number(bookingTrip.route_details?.price || 0) *
                    Number(seats)
                  )}
                </strong>
              </div>

              <button
                type="button"
                className="glass-primary-button glass-primary-button-large"
                onClick={createBooking}
                disabled={loading || !seats}
              >
                {loading
                  ? 'Creating booking…'
                  : autoCount ? `Book ${autoCount} seat${autoCount === 1 ? '' : 's'}`
                  : seats ? `Book seat${seats === 1 ? '' : 's'} ${[...pickedSeats].sort((a, b) => a - b).join(', ')}` : 'Pick a seat first'}
              </button>
            </div>
          </Modal>
      )}

      {/* =====================================================
          EXISTING PAYMENT FLOW
          ===================================================== */}

      {paymentBooking && (
        <PaymentModal
          booking={bookings.find((b) => b.booking_id === paymentBooking.booking_id) || paymentBooking}
          onClose={closePayment}
          onStarted={markPaymentStarted}
          onPaid={refresh}
          onPaymentConfirmed={handleBookingMapEntry}
          onCashReserved={handleBookingMapEntry}
        />
      )}

      {trackingBooking && (
        <LiveTripModal
          booking={trackingBooking}
          onClose={() => setTrackingBooking(null)}
        />
      )}

    </div>
  </Shell>;
}
