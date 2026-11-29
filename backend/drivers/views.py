import uuid
from datetime import datetime, time, timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404

from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated

from companies.models import Company, Trip, TripSimulation
from connect.ids import parse_id
from users.models import CustomUser
from users.permissions import (
    can_manage_company,
)
from .models import Driver
from .serializers import DriverSerializer
from rest_framework.decorators import throttle_classes
from .throttles import DriverLocationThrottle
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from users.identity import drivers_for_user, is_driver_account_for
from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.db.models import Q
from users.phone import canonical_phone, phone_variants
from users.route_scope import operator_route_ids


COMPANY_STAFF_ROLES = {
    'company_manager',
    'company_auditor',
    'company_operator',
}


def _is_company_staff(user):
    return (
        user
        and user.is_authenticated
        and not user.is_superuser
        and user.role in COMPANY_STAFF_ROLES
    )


def _can_view_driver(user, driver):
    """
    Superusers: any driver.
    Company staff: drivers in their own company.
    A driver: their own record.
    Everyone else (anonymous, passengers): no access.
    """
    if not user or not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    if _is_company_staff(user):
        return (
            user.company_id is not None
            and user.company_id == driver.company_id
        )

    if getattr(user, 'role', None) == 'driver':
        return is_driver_account_for(user, driver)

    return False


# A route-scoped operator still needs every conductor's name and bus to assign trips, but a
# conductor's phone and live position belong only to the operators of the routes they drive.
PRIVATE_DRIVER_FIELDS = ('phone_number', 'latitude', 'longitude', 'location_updated_at')


def _drivers_on_routes(driver_ids, route_ids):
    now = timezone.now()
    return set(Trip.objects.filter(
        driver_id__in=driver_ids, route_id__in=route_ids,
        departure_at__gte=now - timedelta(hours=12), departure_at__lte=now + timedelta(hours=36),
    ).exclude(status='cancelled').values_list('driver_id', flat=True))


def _scoped_driver_data(user, rows):
    """Serialized drivers, with the private fields blanked for drivers a route-scoped
    operator does not handle today."""
    route_ids = operator_route_ids(user)
    data = DriverSerializer(rows, many=True).data
    if route_ids is None:
        return data
    mine = _drivers_on_routes([d['id'] for d in data], route_ids)
    for d in data:
        if d['id'] not in mine:
            for f in PRIVATE_DRIVER_FIELDS:
                if f in d:
                    d[f] = None
    return data


def _driver_logins(driver):
    """The login accounts that stand for this driver: same phone, driver role, same company."""
    return (
        get_user_model().objects.select_for_update()
        .filter(role='driver', phone_number__in=phone_variants(driver.phone_number))
        .filter(Q(company__isnull=True) | Q(company_id=driver.company_id))
    )


def _release_login(user):
    """Close a removed driver's login and free its phone. The row stays, because
    bookings and payments may point at it; delete_account anonymises the same way."""
    user.username = f'deleted_{user.pk}_{uuid.uuid4().hex[:12]}'
    user.phone_number = None
    user.is_active = False
    user.set_unusable_password()
    user.save(update_fields=['username', 'phone_number', 'is_active', 'password'])
    user.push_subscriptions.all().delete()


def _unused_passenger(user):
    """A passenger account that never did anything: nothing to lose by turning it into a driver login."""
    from bookings.models import Booking
    from charters.models import CharterRequest
    from deliveries.models import Parcel
    from wallets.models import Wallet

    return (
        user.role == 'passenger' and user.company_id is None
        and not user.is_staff and not user.is_superuser
        and not Booking.objects.filter(user=user).exists()
        and not Parcel.objects.filter(sender=user).exists()
        and not CharterRequest.objects.filter(passenger=user).exists()
        and not Wallet.objects.filter(user=user).filter(
            Q(available_balance__gt=0) | Q(held_balance__gt=0)).exists()
    )


def _can_manage_driver(user, driver):
    """
    Check whether a user may modify or delete a driver.

    Superusers:
        Global access.

    Company Managers:
        May manage drivers belonging to their company.

    Auditors/Operators:
        Read-only.

    Drivers:
        Cannot modify driver records through this endpoint.
        They use their own location endpoint instead.
    """
    if not user or not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    return can_manage_company(user, driver.company)


@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def driver_list(request):
    """
    GET:
        Driver listing for authenticated company staff, optionally filtered by company_id.

        Company staff are restricted to their own company.

    POST:
        Only Company Managers or superusers may create a driver.
    """
    if request.method == 'GET':
        if not request.user.is_authenticated:
            return Response(
                {'error': 'Login required.'},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not (
            request.user.is_superuser
            or _is_company_staff(request.user)
        ):
            return Response(
                {'error': 'Staff access required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        company_id = request.query_params.get('company_id')
        if company_id and parse_id(company_id) is None:
            return Response(
                {'error': 'company_id must be a valid id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        queryset = Driver.objects.select_related(
            'company'
        ).all().order_by('id')

        if request.user.is_authenticated and not request.user.is_superuser:
            if _is_company_staff(request.user):
                if request.user.company_id is None:
                    return Response(
                        {'error': 'Company assignment required.'},
                        status=status.HTTP_403_FORBIDDEN,
                    )

                if (
                    company_id
                    and str(company_id) != str(request.user.company_id)
                ):
                    return Response(
                        {
                            'error':
                            'You cannot access drivers from another company.'
                        },
                        status=status.HTTP_403_FORBIDDEN,
                    )

                queryset = queryset.filter(
                    company_id=request.user.company_id
                )

            elif company_id:
                queryset = queryset.filter(
                    company_id=company_id
                )

        elif company_id:
            queryset = queryset.filter(
                company_id=company_id
            )

        return Response(
            _scoped_driver_data(request.user, queryset),
            status=status.HTTP_200_OK,
        )

    # POST — driver creation
    if not request.user.is_authenticated:
        return Response(
            {'error': 'Login required to add a driver.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    # Company assignment is controlled by the server.
    #
    # Platform admin / superuser:
    #     may choose the company from the submitted company field.
    #
    # Company manager:
    #     must use the company attached to the authenticated account.
    #     Any submitted company value is deliberately ignored.
    if request.user.is_superuser:
        requested_company_id = request.data.get('company')

        if not requested_company_id:
            return Response(
                {'error': 'company is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        requested_company_id = parse_id(requested_company_id)
        if requested_company_id is None:
            return Response(
                {'error': 'company must be a valid id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company = get_object_or_404(
            Company,
            id=requested_company_id,
        )
    else:
        if request.user.role != 'company_manager':
            return Response(
                {
                    'error':
                    'Only a Company Manager can add drivers.'
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if request.user.company_id is None:
            return Response(
                {'error': 'Company assignment required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        company = get_object_or_404(
            Company,
            id=request.user.company_id,
        )

    # Authorization must happen before credential validation.
    if not can_manage_company(request.user, company):
        return Response(
            {
                'error':
                'Only a Company Manager can add drivers '
                'for their company.'
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    # The company was decided above; a submitted company is read-only and ignored.
    serializer = DriverSerializer(data=request.data, context={'company_id': company.id})

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST,
        )

    from users.phone import canonical_phone

    phone_number = canonical_phone(str(request.data.get('phone_number', '')).strip())
    password = request.data.get('password')

    if not phone_number:
        return Response(
            {'error': 'phone_number is required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not password:
        return Response(
            {'error': 'password is required when creating a driver.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError as DjangoValidationError

    try:
        validate_password(password)
    except DjangoValidationError as exc:
        return Response(
            {'error': ' '.join(exc.messages)},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if Driver.objects.filter(phone_number=phone_number).exists():
        return Response(
            {'error': 'That phone number is already assigned to a driver.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    holders = list(CustomUser.objects.filter(phone_number__in=phone_variants(phone_number)))
    if len(holders) > 1 or any(
        h.is_superuser or h.is_staff or h.role != 'passenger' or h.company_id is not None
        for h in holders
    ):
        return Response(
            {'error': 'That phone number is already linked to a user.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # The driver login uses phone_number + password.
    # Generate an internal Django username automatically.
    username_base = (
        f"driver_{phone_number}"
        .replace("+", "")
        .replace(" ", "")
        .replace("-", "")
    )

    username = username_base
    suffix = 1

    while CustomUser.objects.filter(username=username).exists():
        suffix += 1
        username = f"{username_base}_{suffix}"

    try:
        with transaction.atomic():
            driver = serializer.save(company=company)

            squatter = (
                CustomUser.objects.select_for_update().filter(pk=holders[0].pk).first()
                if holders else None
            )
            if squatter is not None:
                # Anyone can sign up with a number they don't own, so a passenger
                # account that never booked, paid or held money must not block the
                # real driver. The manager's password replaces theirs.
                if not _unused_passenger(squatter):
                    transaction.set_rollback(True)   # undo the driver row made above
                    return Response(
                        {'error': 'That phone number belongs to a passenger account that has '
                                  'bookings or money on it. Ask them to close it in Settings, '
                                  'or use another number.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                squatter.role = 'driver'
                squatter.company = company
                squatter.phone_number = phone_number
                squatter.is_active = True
                squatter.set_password(password)
                squatter.save()
                squatter.push_subscriptions.all().delete()
            else:
                CustomUser.objects.create_user(
                    username=username,
                    phone_number=phone_number,
                    password=password,
                    role='driver',
                    company=company,
                )
    except IntegrityError:
        # Another request took the bus or the phone number after validation.
        bus = serializer.validated_data.get('bus')
        if bus and Driver.objects.filter(bus=bus).exists():
            return Response(
                {'error': f'Fleet number {bus.bus_number} already belongs to another conductor.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {'error': 'That phone number is already in use.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response(
        DriverSerializer(driver).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET', 'PATCH', 'PUT', 'DELETE'])
@permission_classes([AllowAny])
def driver_detail(request, driver_id):
    """
    Retrieve, update, or delete a driver.

    GET:
        Authenticated company staff only.

        Company staff are restricted to their own company.

    PATCH/PUT/DELETE:
        Company Managers may modify their own company's drivers.
        Superusers may modify any driver.
        Auditors, Operators, Drivers, and Passengers cannot modify drivers.
    """
    driver = get_object_or_404(
        Driver.objects.select_related('company'),
        id=driver_id,
    )

    if request.method == 'GET':
        if not _can_view_driver(request.user, driver):
            return Response(
                {
                    'error':
                    'You cannot access drivers from another company.'
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        return Response(
            _scoped_driver_data(request.user, [driver])[0],
            status=status.HTTP_200_OK,
        )

    if not _can_manage_driver(request.user, driver):
        return Response(
            {
                'error':
                'Only a Company Manager can modify drivers.'
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == 'DELETE':
        try:
            with transaction.atomic():
                locked_driver = (
                    Driver.objects
                    .select_for_update()
                    .get(pk=driver.pk)
                )

                has_trip_history = locked_driver.trips.exists()
                has_booking_history = (
                    locked_driver.assigned_bookings.exists()
                )

                if has_trip_history or has_booking_history:
                    return Response(
                        {
                            'error': (
                                'This driver has operational history and '
                                'cannot be deleted. Deactivate the driver '
                                'instead so historical trips, bookings, '
                                'payments and boarding records remain '
                                'available.'
                            ),
                            'is_available': locked_driver.is_available,
                        },
                        status=status.HTTP_409_CONFLICT,
                    )

                for login in _driver_logins(locked_driver):
                    _release_login(login)
                locked_driver.delete()

        except Driver.DoesNotExist:
            return Response(
                {'error': 'Driver not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {'message': 'Driver removed successfully.'},
            status=status.HTTP_200_OK,
        )

    serializer = DriverSerializer(
        driver,
        data=request.data,
        partial=request.method == 'PATCH',
    )

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Company is controlled by the server.
    # A manager cannot move a driver to another company.
    save_kwargs = {'company': driver.company}
    new_phone = None
    old_phone = canonical_phone(driver.phone_number) if driver.phone_number else ''

    if 'phone_number' in serializer.validated_data:
        new_phone = canonical_phone(serializer.validated_data['phone_number'] or '')
        if old_phone and not new_phone:
            return Response(
                {'error': 'A driver must keep a phone number: it is their login.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if new_phone:
            save_kwargs['phone_number'] = new_phone

    try:
        with transaction.atomic():
            if new_phone and new_phone != old_phone:
                logins = list(
                    get_user_model().objects.select_for_update()
                    .filter(
                        role='driver',
                        phone_number__in=phone_variants(driver.phone_number),
                    )
                    .filter(Q(company__isnull=True) | Q(company_id=driver.company_id))
                )
                if len(logins) > 1:
                    return Response(
                        {'error': 'More than one login account matches this driver. Resolve that first.'},
                        status=status.HTTP_409_CONFLICT,
                    )

                new_variants = phone_variants(new_phone)
                taken_by_driver = (
                    Driver.objects.filter(phone_number__in=new_variants)
                    .exclude(pk=driver.pk)
                    .exists()
                )
                taken_by_user = (
                    get_user_model().objects.filter(phone_number__in=new_variants)
                    .exclude(pk__in=[u.pk for u in logins])
                    .exists()
                )
                if taken_by_driver or taken_by_user:
                    return Response(
                        {'error': 'That phone number is already in use.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                for login in logins:
                    login.phone_number = new_phone
                    login.save(update_fields=['phone_number'])

            serializer.save(**save_kwargs)
            if 'is_available' in serializer.validated_data:
                # The only "deactivate" the app offers: it must also cut the login.
                _driver_logins(driver).update(is_active=serializer.validated_data['is_available'])
    except IntegrityError:
        bus = serializer.validated_data.get('bus')
        if bus and Driver.objects.filter(bus=bus).exclude(pk=driver.pk).exists():
            return Response(
                {'error': f'Fleet number {bus.bus_number} already belongs to another conductor.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {'error': 'That phone number is already in use.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response(
        DriverSerializer(driver).data,
        status=status.HTTP_200_OK,
    )


def _can_manage_driver_location(request, driver):
    """
    Determine whether the authenticated user can access or update
    this driver's operational location.

    Superuser:
        Any driver.

    Driver:
        Own driver record only.

    Company Manager:
        Drivers belonging to their company.

    Auditor/Operator:
        No access to the location-management endpoint.
    """
    user = request.user

    if not user or not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    if user.role == 'driver':
        return is_driver_account_for(user, driver)

    return can_manage_company(user, driver.company)


def _read_fix_quality(data):
    """
    Optional `fix_at` (ISO 8601 with a timezone: the device's own fix time) and
    `accuracy_m`. Returns (fixed_at or None, accuracy_m or None, error or None).
    A fix time ahead of the server clock is clamped to now, so a phone with a
    fast clock cannot make every later fix look out of order.
    """
    fixed_at = None
    raw = data.get('fix_at')
    if raw not in (None, ''):
        try:
            fixed_at = parse_datetime(str(raw))
        except ValueError:
            fixed_at = None
        if fixed_at is None or timezone.is_naive(fixed_at):
            return None, None, 'fix_at must be an ISO 8601 time with a timezone.'
        fixed_at = min(fixed_at, timezone.now())

    accuracy_m = None
    raw = data.get('accuracy_m')
    if raw not in (None, ''):
        try:
            if isinstance(raw, bool):
                raise TypeError
            accuracy_m = float(raw)
        except (TypeError, ValueError):
            return None, None, 'accuracy_m must be a number.'
        if not 0 <= accuracy_m < float('inf'):
            return None, None, 'accuracy_m must be zero or more.'
    return fixed_at, accuracy_m, None


def record_driver_fix(driver, latitude, longitude, simulated=False, fixed_at=None):
    """Save a driver position and run the auto-depart and stage-queue hooks."""
    prev = (driver.latitude, driver.longitude)
    prev_at = driver.location_updated_at
    driver.latitude = latitude
    driver.longitude = longitude
    driver.location_updated_at = fixed_at or timezone.now()
    driver.save(
        update_fields=['latitude', 'longitude', 'location_updated_at']
    )
    # Simulated points would paint fake traffic, so only real fixes are kept.
    if not simulated:
        from .traffic import keep_ping
        keep_ping(driver, latitude, longitude, driver.location_updated_at)
    try:
        from bookings.departure import auto_depart_on_movement
        auto_depart_on_movement(driver, prev[0], prev[1], latitude, longitude)
        # A simulation must never move a real stage queue.
        if not simulated:
            from fleet.queue import on_fix
            on_fix(driver, latitude, longitude, (*prev, prev_at))
    except Exception:
        import logging
        logging.getLogger(__name__).exception('auto-depart hook failed')


# A phone GPS fix outdoors is 3-20 m; Wi-Fi/IP guesses are 100 m to km off.
MAX_FIX_ACCURACY_M = 50
# No matatu covers ground faster than this between two fixes.
MAX_FIX_SPEED_KMH = 140
# Implied speed is checked against the last fix up to this old; a bus can be far away after a gap.
MAX_SPEED_CHECK_GAP_S = 30 * 60


def _imprecise_fix(driver, latitude, longitude, accuracy, fixed_at=None):
    """Why this fix must not move the bus, or None if it is fine."""
    # Every browser reports accuracy; a fix without it cannot be trusted.
    try:
        if isinstance(accuracy, bool):
            raise TypeError
        accuracy = float(accuracy)
    except (TypeError, ValueError):
        return 'no_accuracy'
    if not 0 < accuracy <= MAX_FIX_ACCURACY_M:
        return 'low_accuracy'
    now = timezone.now()
    if fixed_at is not None and now - fixed_at > timedelta(seconds=settings.GPS_FIX_MAX_AGE_SECONDS):
        return 'stale'
    if (
        fixed_at is not None
        and driver.location_updated_at is not None
        and fixed_at <= driver.location_updated_at
    ):
        return 'out_of_order'
    if driver.latitude is None or driver.location_updated_at is None:
        return None
    seconds = ((fixed_at or now) - driver.location_updated_at).total_seconds()
    if seconds <= 0 or seconds > MAX_SPEED_CHECK_GAP_S:
        return None  # an older last fix says nothing about speed
    from bookings.departure import _metres
    metres = _metres(float(driver.latitude), float(driver.longitude), latitude, longitude)
    if metres > 100 and metres / seconds * 3.6 > MAX_FIX_SPEED_KMH:
        return 'jump'
    return None


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([DriverLocationThrottle])
def driver_location(request, driver_id):
    """
    GET:
        Return driver location.

    POST:
        Driver can update their own location.
        Company Manager may update a company driver's location.
    """
    # fleet_settings is joined so the stage-queue hook costs no query when it is off.
    driver = get_object_or_404(
        Driver.objects.select_related('company', 'company__fleet_settings'),
        id=driver_id,
    )

    if not _can_manage_driver_location(request, driver):
        return Response(
            {'error': 'Not authorized for this driver.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == 'GET':
        return Response(
            {
                'driver_id': driver.id,
                'name': driver.name,
                'latitude': driver.latitude,
                'longitude': driver.longitude,
                'location_updated_at': driver.location_updated_at,
            },
            status=status.HTTP_200_OK,
        )

    latitude = request.data.get('latitude')
    longitude = request.data.get('longitude')

    if latitude is None or longitude is None:
        return Response(
            {'error': 'latitude and longitude are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        latitude = float(latitude)
        longitude = float(longitude)
    except (TypeError, ValueError):
        return Response(
            {'error': 'Invalid coordinates.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return Response(
            {'error': 'Coordinates are out of range.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    fixed_at, accuracy_m, error = _read_fix_quality(request.data)
    if error:
        return Response({'error': error}, status=status.HTTP_400_BAD_REQUEST)
    accuracy = request.data.get('accuracy')
    if accuracy is None:
        accuracy = accuracy_m
    ignored = _imprecise_fix(driver, latitude, longitude, accuracy, fixed_at)
    if ignored:
        # 200, not an error: the phone keeps sending and the next good fix counts.
        return Response(
            {'ignored': ignored, 'driver_id': driver.id,
             'latitude': driver.latitude, 'longitude': driver.longitude,
             'location_updated_at': driver.location_updated_at},
            status=status.HTTP_200_OK,
        )

    record_driver_fix(driver, latitude, longitude, fixed_at=fixed_at)
    # A real GPS post means a real driver is driving: end any admin simulation.
    TripSimulation.objects.filter(
        trip__driver=driver, status='running'
    ).update(status='stopped')

    return Response(
        {
            'message': 'Driver location updated.',
            'ignored': False,
            'driver_id': driver.id,
            'latitude': driver.latitude,
            'longitude': driver.longitude,
            'location_updated_at': driver.location_updated_at,
        },
        status=status.HTTP_200_OK,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def my_driver_profile(request):
    """
    Return the Driver record linked to the authenticated driver account.
    """
    if request.user.role != 'driver' and not request.user.is_superuser:
        return Response(
            {'error': 'Driver account required.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    driver = Driver.objects.select_related(
        'company'
    ).filter(
        pk__in=drivers_for_user(request.user).values('pk')
    ).first()

    if not driver:
        return Response(
            {'error': 'No driver profile is linked to this account.'},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(
        DriverSerializer(driver).data,
        status=status.HTTP_200_OK,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def my_driver_timetable(request):
    """Return the authenticated driver's assigned trips for the next seven local days."""
    if request.user.role != 'driver':
        return Response(
            {'error': 'Driver account required.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    driver_ids = drivers_for_user(request.user).values('pk')
    if not driver_ids.exists():
        return Response(
            {'error': 'No driver profile is linked to this account.'},
            status=status.HTTP_404_NOT_FOUND,
        )

    start_date = timezone.localdate()
    end_date = start_date + timedelta(days=7)
    start_at = timezone.make_aware(datetime.combine(start_date, time.min))
    end_at = timezone.make_aware(datetime.combine(end_date, time.min))
    trips = (
        Trip.objects.filter(
            driver_id__in=driver_ids,
            departure_at__gte=start_at,
            departure_at__lt=end_at,
        )
        .select_related('driver', 'route', 'bus')
        .order_by('departure_at', 'id')
    )

    return Response(
        {
            'start_date': start_date.isoformat(),
            'end_date': (end_date - timedelta(days=1)).isoformat(),
            'trips': [
                {
                    'id': trip.id,
                    'departure_at': trip.departure_at,
                    'status': trip.status,
                    'route_name': trip.route.name,
                    'start_point': trip.route.start_point,
                    'end_point': trip.route.end_point,
                    'bus_number': trip.bus.bus_number if trip.bus_id else trip.driver.bus_number,
                    'bus_plate': trip.bus.registration_number if trip.bus_id else None,
                    'capacity': trip.capacity,
                }
                for trip in trips
            ],
        },
        status=status.HTTP_200_OK,
    )
