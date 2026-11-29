import hmac
import uuid
from django.conf import settings
from django.utils import timezone
from django.contrib.auth import authenticate, login, logout
from django.http import JsonResponse
from django.middleware.csrf import CsrfViewMiddleware, get_token
from django.views.decorators.csrf import ensure_csrf_cookie
from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import status
from django.contrib.auth.hashers import make_password
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from .models import CustomUser
from .phone import canonical_phone, phone_variants
from wallets.models import Wallet
from .otp import check_code, issue_code
from .phone import KENYA_MOBILE
from .throttles import (
    AdminSignupThrottle,
    LoginIPThrottle,
    SignupCodeIPThrottle,
    SignupCodePhoneThrottle,
    SignupIPThrottle,
    clear_login_failures,
    reserve_login_attempt,
)
from .serializers import UserSerializer, CompanyStaffSerializer
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError


def normalize_phone_number(phone_number):
    digits = ''.join(character for character in (phone_number or '') if character.isdigit())
    if digits.startswith('254'):
        return f'+{digits}'
    if digits.startswith('0'):
        return f'+254{digits[1:]}'
    return f'+254{digits}' if digits else ''


# The same body the serializer gives for an exact duplicate, so a phone that
# is taken never looks different from one spelled another way.
PHONE_TAKEN = {'phone_number': ['user with this phone number already exists.']}


def signup_phone(raw):
    """The canonical phone for a signup body value, or '' when it is not usable text."""
    if not isinstance(raw, str) or not raw.isascii():
        return ''
    canonical = canonical_phone(raw)
    return canonical if any(ch.isdigit() for ch in canonical) else ''


def is_claimable_walk_in(user):
    """A password-less passenger account made by a walk-in booking."""
    return (
        user.is_active
        and user.role == 'passenger'
        and not user.has_usable_password()
        and not user.is_superuser
        and not user.is_staff
        and user.company_id is None
    )


def code_needed(code):
    """The 400 that tells the page to show its code step."""
    message = (
        'That code is wrong or has expired. Request a new code and try again.' if code
        else 'Confirm this number first: tap "Send code", then enter the 6-digit code we text to it.'
    )
    return Response({'error': message, 'code_required': True}, status=status.HTTP_400_BAD_REQUEST)


def claim_walk_in_account(request, data, phone):
    """Give the owner of a walk-in phone a password, keeping the booking history.

    Returns the claimed user, a Response when the body is invalid or the phone
    is not claimable, or None when no account has that phone.
    """
    with transaction.atomic():
        rows = list(
            CustomUser.objects.select_for_update()
            .filter(phone_number__in=phone_variants(phone))
        )
        if not rows:
            return None
        # Wallet money is never handed over by a claim, even a proven one.
        if (
            len(rows) > 1
            or not is_claimable_walk_in(rows[0])
            or Wallet.objects.filter(user=rows[0]).filter(
                Q(available_balance__gt=0) | Q(held_balance__gt=0)).exists()
        ):
            return Response(PHONE_TAKEN, status=status.HTTP_400_BAD_REQUEST)
        user = rows[0]
        serializer = UserSerializer(data=data)
        serializer.fields['phone_number'].validators = [
            v for v in serializer.fields['phone_number'].validators
            if v.__class__.__name__ != 'UniqueValidator'
        ]
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        # Knowing a number is not owning it: the history goes only to whoever
        # can read the SMS sent to that phone.
        if not check_code(phone, data.get('code')):
            return code_needed(data.get('code'))
        first, _, last = serializer.validated_data['name'].partition(' ')
        user.set_password(serializer.validated_data['password'])
        user.first_name, user.last_name = first, last
        user.save(update_fields=['password', 'first_name', 'last_name'])
        return user


def stamp_terms(user):
    user.terms_version = settings.TERMS_VERSION
    user.terms_accepted_at = timezone.now()
    user.save(update_fields=['terms_version', 'terms_accepted_at'])


def session_role(user):
    """Platform admin is is_superuser and nothing else: a stored
    'platform_admin' role without superuser grants nothing, so it must not
    open the admin screens either."""
    if user.is_superuser:
        return 'platform_admin'
    if user.role == 'platform_admin':
        return 'passenger'
    return user.role


def serialize_session_user(user):
    company = getattr(user, 'company', None)
    return {
        'id': user.id,
        'name': user.display_name,
        'username': user.username,
        'email': user.email,
        'phone': user.phone_number,
        'phone_number': user.phone_number,
        'location': user.location,
        'role': session_role(user),
        'company_id': user.company_id,
        'company_name': company.name if company else None,
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser,
        'integrity_score': user.integrity_score,
        'can_pay_cash': user.can_pay_cash,
        'cash_enabled': settings.CASH_ENABLED,
        'trips_counted': user.boarded_count + user.no_show_count,
    }


def csrf_refused(request):
    """A 403 Response unless the request carries a valid CSRF token and a trusted Origin.

    login and signup are AllowAny, so DRF's session authentication never runs
    its own CSRF check on them; a cross-site form could otherwise sign a
    victim's browser into an account chosen by the attacker.
    """
    check = CsrfViewMiddleware(lambda request: None)
    check.process_request(request._request)
    reason = check.process_view(request._request, None, (), {})
    if reason is None:
        return None
    return Response(
        {'error': 'CSRF check failed. Reload the page and try again.'},
        status=status.HTTP_403_FORBIDDEN,
    )


@ensure_csrf_cookie
def csrf_token(request):
    return JsonResponse({'csrfToken': get_token(request)})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([SignupIPThrottle, AnonRateThrottle])
def signup(request):
    refused = csrf_refused(request)
    if refused is not None:
        return refused
    data = request.data.copy()
    data['phone_number'] = signup_phone(data.get('phone_number'))

    if not data.get('phone_number') or not data.get('password'):
        return Response(
            {'error': 'Phone number and password are required.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if len(str(data.get('password') or '')) < 8:
        return Response(
            {'error': 'Password must be at least 8 characters long.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if str(data.get('accept_terms')).lower() not in ('true', '1', 'on'):
        return Response(
            {'error': 'Accept the Terms of Service and Privacy Policy to create an account.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    claimed = claim_walk_in_account(request, data, data['phone_number'])
    if isinstance(claimed, Response):
        return claimed
    if claimed is not None:
        stamp_terms(claimed)
        login(request, claimed)
        return Response(
            {'message': 'Account created', 'user': serialize_session_user(claimed)},
            status=status.HTTP_201_CREATED,
        )

    serializer = UserSerializer(data=data)
    if serializer.is_valid():
        if settings.SIGNUP_OTP_REQUIRED and not check_code(data['phone_number'], data.get('code')):
            return code_needed(data.get('code'))
        try:
            with transaction.atomic():
                user = serializer.save()
                stamp_terms(user)
        except IntegrityError:
            return Response(PHONE_TAKEN, status=status.HTTP_400_BAD_REQUEST)
        login(request, user)
        return Response(
            {'message': 'Account created', 'user': serialize_session_user(user)},
            status=status.HTTP_201_CREATED,
        )

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


def phone_needs_code(phone):
    """Whether signing up with this phone will ask for a code."""
    rows = list(CustomUser.objects.filter(phone_number__in=phone_variants(phone))[:2])
    if not rows:
        return settings.SIGNUP_OTP_REQUIRED
    return len(rows) == 1 and is_claimable_walk_in(rows[0])


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([SignupCodePhoneThrottle, SignupCodeIPThrottle])
def signup_code(request):
    """Text a 6-digit code to a phone that has to prove it is theirs before signing up.

    The answer is the same whether or not a text went out, so this cannot be
    used to find out which numbers have an account.
    """
    refused = csrf_refused(request)
    if refused is not None:
        return refused
    phone = signup_phone(request.data.get('phone_number'))
    if not KENYA_MOBILE.match(phone):
        return Response({'error': 'Enter a valid Kenyan mobile number.'}, status=status.HTTP_400_BAD_REQUEST)
    if phone_needs_code(phone):
        from notifications.sms import send_signup_code_sms
        send_signup_code_sms(phone, issue_code(phone))
    return Response({'message': 'If this number can sign up, a code is on its way.'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([AdminSignupThrottle])
def admin_signup(request):
    if not getattr(settings, 'ALLOW_ADMIN_SIGNUP', False):
        return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

    admin_code = request.data.get('admin_code')
    if not admin_code or not hmac.compare_digest(
        str(admin_code).encode(),
        str(getattr(settings, 'ADMIN_SIGNUP_CODE', '') or '').encode()):
        return Response(
            {'error': 'Invalid or missing admin access code'},
            status=status.HTTP_403_FORBIDDEN,
        )

    data = request.data.copy()
    data['phone_number'] = signup_phone(data.get('phone_number'))

    if data['phone_number'] and CustomUser.objects.filter(
            phone_number__in=phone_variants(data['phone_number'])).exists():
        return Response(PHONE_TAKEN, status=status.HTTP_400_BAD_REQUEST)

    serializer = UserSerializer(data=data)
    if serializer.is_valid():
        with transaction.atomic():
            user = serializer.save()
            user.role = 'platform_admin'
            user.is_staff = True
            user.is_superuser = True
            user.save(update_fields=['role', 'is_staff', 'is_superuser'])
            login(request, user)

        return Response(
            {
                'message': 'Admin account created securely',
                'user': serialize_session_user(user),
            },
            status=status.HTTP_201_CREATED,
        )

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LoginIPThrottle])
def user_login(request):
    refused = csrf_refused(request)
    if refused is not None:
        return refused
    raw_phone = request.data.get('phone_number')
    password = request.data.get('password')

    if not raw_phone or not password:
        return Response(
            {
                'error': 'Phone number and password are required.'
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if (
        not isinstance(raw_phone, str) or not isinstance(password, str)
        or '\x00' in raw_phone or '\x00' in password
        or len(raw_phone) > 32 or len(password) > 1024
    ):
        return Response(
            {'error': 'Enter your phone number and password as plain text.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    client_ip = LoginIPThrottle().get_ident(request)
    if reserve_login_attempt(raw_phone, client_ip):
        return Response(
            {'error': 'Too many failed attempts. Try again in an hour.'},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    user_obj = (
        CustomUser.objects
        .select_related('company')
        .filter(phone_number__in=phone_variants(raw_phone))
        .first()
    )

    if user_obj is None:
        # Spend the same hashing time as a real check so response timing
        # does not reveal which phone numbers are registered.
        make_password(password)
        user = None
    else:
        user = authenticate(
            request,
            username=user_obj.username,
            password=password,
        )

    if user is None:
        return Response(
            {'error': 'Invalid phone number or password.'},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    clear_login_failures(raw_phone)

    if not user.is_active:
        return Response(
            {'error': 'Account is disabled.'},
            status=status.HTTP_403_FORBIDDEN,
        )

    login(request, user)

    return Response(
        {
            'message': 'Login successful',
            'user': serialize_session_user(user),
        },
        status=status.HTTP_200_OK,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def user_logout(request):
    logout(request)
    return Response({'message': 'Logged out'})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def user_profile(request):
    return Response(serialize_session_user(request.user))


MAX_PHONES = 5


def _push_endpoint_ok(endpoint):
    from notifications.push import endpoint_allowed

    return endpoint_allowed(endpoint)


def _push_key_ok(value, size):
    from notifications.push import unb64u

    try:
        raw = unb64u(value)
    except Exception:
        return False
    return isinstance(value, str) and len(raw) == size and (size != 65 or raw[0] == 4)


@api_view(['GET', 'POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def push_subscription(request):
    """GET: key to subscribe with. POST: save this phone. DELETE: forget it."""
    from notifications.push import public_key
    from .models import PushSubscription

    if request.method == 'GET':
        return Response({'public_key': public_key()})

    endpoint = request.data.get('endpoint')
    if request.method == 'DELETE':
        PushSubscription.objects.filter(user=request.user, endpoint=endpoint).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    keys = request.data.get('keys') or {}
    if not isinstance(keys, dict) or not _push_endpoint_ok(endpoint) or not (
            _push_key_ok(keys.get('p256dh'), 65) and _push_key_ok(keys.get('auth'), 16)):
        return Response({'error': 'This browser sent an invalid push subscription.'},
                        status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        # A phone that switches account moves with the endpoint.
        PushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={'user': request.user, 'p256dh': keys['p256dh'], 'auth': keys['auth']},
        )
        stale = PushSubscription.objects.filter(user=request.user).order_by('-created_at')[MAX_PHONES:]
        PushSubscription.objects.filter(pk__in=list(stale.values_list('pk', flat=True))).delete()
    return Response({'subscribed': True}, status=status.HTTP_201_CREATED)


@api_view(['GET'])
@permission_classes([AllowAny])
def user_api_root(request):
    # The platform-admin Users screen reads the directory from this URL.
    if request.user.is_authenticated and request.user.is_superuser:
        users = CustomUser.objects.select_related('company').order_by('id')
        return Response([
            {
                'id': u.id,
                'username': u.username,
                'email': u.email,
                'phone_number': u.phone_number,
                'role': session_role(u),
                'company': u.company_id,
                'company_name': u.company.name if u.company else None,
                'is_active': u.is_active,
            }
            for u in users
        ])
    return Response(
        {
            'message': 'CONNECT Users API',
            'endpoints': {
                'csrf': '/api/users/csrf/',
                'signup': '/api/users/signup/',
                'register': '/api/users/register/',
                'login': '/api/users/login/',
                'logout': '/api/users/logout/',
                'profile': '/api/users/profile/',
            },
        }
    )


COMPANY_STAFF_ROLES = {
    'company_manager',
    'company_auditor',
    'company_operator',
}


def _can_manage_staff(user):
    """Only company managers and platform superusers can manage staff."""
    return (
        user.is_authenticated
        and (
            user.is_superuser
            or (
                user.role == 'company_manager'
                and user.company_id is not None
            )
        )
    )


def _can_view_staff(user):
    """Company staff can view their own company's staff."""
    return (
        user.is_authenticated
        and (
            user.is_superuser
            or (
                user.role in COMPANY_STAFF_ROLES
                and user.company_id is not None
            )
        )
    )


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def company_staff(request):
    """
    List or create company staff.

    GET:
        Managers, auditors and operators can view staff in their company.
        Superusers can view staff across all companies.

    POST:
        Only managers and superusers can create staff.
    """
    user = request.user

    if request.method == 'GET':
        if not _can_view_staff(user):
            return Response(
                {'error': 'You are not authorized to view company staff.'},
                status=status.HTTP_403_FORBIDDEN
            )

        queryset = CustomUser.objects.select_related('company').filter(
            role__in=COMPANY_STAFF_ROLES
        )

        if not user.is_superuser:
            queryset = queryset.filter(company_id=user.company_id)

        queryset = queryset.order_by('id')

        return Response(
            CompanyStaffSerializer(queryset, many=True).data,
            status=status.HTTP_200_OK
        )

    if not _can_manage_staff(user):
        return Response(
            {'error': 'Only a Company Manager can manage company staff.'},
            status=status.HTTP_403_FORBIDDEN
        )

    requested_company_id = request.data.get('company')

    if user.is_superuser:
        if not requested_company_id:
            return Response(
                {'error': 'company is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        try:
            company_id = int(requested_company_id)
        except (TypeError, ValueError):
            return Response(
                {'company': ['company must be a company id (a whole number).']},
                status=status.HTTP_400_BAD_REQUEST
            )
    else:
        company_id = user.company_id

        if (
            requested_company_id
            and str(requested_company_id) != str(company_id)
        ):
            return Response(
                {'error': 'You cannot create staff for another company.'},
                status=status.HTTP_403_FORBIDDEN
            )

    from companies.models import Company

    try:
        company = Company.objects.get(id=company_id)
    except Company.DoesNotExist:
        return Response(
            {'error': 'Company not found.'},
            status=status.HTTP_404_NOT_FOUND
        )

    serializer = CompanyStaffSerializer(data=request.data)

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST
        )

    role = serializer.validated_data.get('role')

    if role not in COMPANY_STAFF_ROLES:
        return Response(
            {'error': 'Invalid company staff role.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    password = request.data.get('password')

    if not password or not isinstance(password, str):
        return Response(
            {'error': 'password is required when creating staff.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        validate_password(password)
    except DjangoValidationError as exc:
        return Response(
            {'error': ' '.join(exc.messages)},
            status=status.HTTP_400_BAD_REQUEST
        )

    username = serializer.validated_data.get('username', '').strip()

    phone = serializer.validated_data.get('phone_number')
    if not username and not phone:
        return Response(
            {'error': 'Give the staff member a phone number or a username.'},
            status=status.HTTP_400_BAD_REQUEST
        )
    if not username:
        username = phone.replace('+', 'user_')

    if CustomUser.objects.filter(username=username).exists():
        return Response(
            {'error': 'A user with this username already exists.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    from users.phone import phone_variants

    if CustomUser.objects.filter(
        phone_number__in=phone_variants(
            serializer.validated_data.get('phone_number')
        )
    ).exists():
        return Response(
            {'error': 'A user with this phone number already exists.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    with transaction.atomic():
        staff_user = CustomUser.objects.create_user(
            username=username,
            email=serializer.validated_data.get('email', ''),
            phone_number=serializer.validated_data.get('phone_number'),
            location=serializer.validated_data.get('location', ''),
            password=password,
        )
        staff_user.role = role
        staff_user.company = company
        staff_user.is_staff = False
        staff_user.is_superuser = False
        staff_user.save(
            update_fields=[
                'role',
                'company',
                'is_staff',
                'is_superuser',
            ]
        )

    return Response(
        CompanyStaffSerializer(staff_user).data,
        status=status.HTTP_201_CREATED
    )


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated])
def company_staff_detail(request, staff_id):
    """
    Update or remove a company staff member.

    Managers can modify staff in their own company.
    Superusers can modify staff globally.
    Auditors and operators are read-only.
    """
    user = request.user

    try:
        staff_user = CustomUser.objects.select_related('company').get(
            id=staff_id
        )
    except CustomUser.DoesNotExist:
        return Response(
            {'error': 'Staff member not found.'},
            status=status.HTTP_404_NOT_FOUND
        )

    if staff_user.is_superuser:
        return Response(
            {'error': 'Superusers cannot be managed through company staff.'},
            status=status.HTTP_403_FORBIDDEN
        )

    is_driver_login = staff_user.role == 'driver'
    if staff_user.role not in COMPANY_STAFF_ROLES and not is_driver_login:
        return Response(
            {'error': 'This user is not a company staff member.'},
            status=status.HTTP_403_FORBIDDEN
        )

    if is_driver_login and (
        request.method != 'PATCH' or not isinstance(request.data, dict)
        or set(request.data) - {'is_active'}
    ):
        # Phone and removal belong to the driver record (/api/drivers/).
        return Response(
            {'error': 'A driver account can only be switched on or off here.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if not user.is_superuser:
        if user.role != 'company_manager':
            return Response(
                {'error': 'Only a Company Manager can manage staff.'},
                status=status.HTTP_403_FORBIDDEN
            )

        if user.company_id is None:
            return Response(
                {'error': 'Company assignment required.'},
                status=status.HTTP_403_FORBIDDEN
            )

        if staff_user.company_id != user.company_id:
            return Response(
                {'error': 'You cannot manage staff from another company.'},
                status=status.HTTP_403_FORBIDDEN
            )

        # Managers are peers: one must not reset another's password or
        # remove them and take the company over.
        if staff_user.role == 'company_manager' and staff_user.pk != user.pk:
            return Response(
                {'error': 'Another manager can only be changed by the platform admin.'},
                status=status.HTTP_403_FORBIDDEN
            )

    if request.method == 'DELETE':
        if staff_user.pk == user.pk:
            return Response(
                {'error': 'You cannot remove your own account.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        if staff_user.bookings.exists():
            # Deleting the user would cascade away their bookings and payments.
            staff_user.is_active = False
            staff_user.save(update_fields=['is_active'])
            return Response(
                {'message': 'Staff member deactivated. Their booking and '
                            'payment records are kept.'},
                status=status.HTTP_200_OK
            )
        staff_user.delete()

        return Response(
            {'message': 'Staff member removed successfully.'},
            status=status.HTTP_200_OK
        )

    serializer = CompanyStaffSerializer(
        staff_user,
        data=request.data,
        partial=True
    )

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST
        )

    new_phone = serializer.validated_data.get('phone_number')
    if new_phone and CustomUser.objects.filter(
        phone_number__in=phone_variants(new_phone)
    ).exclude(pk=staff_user.pk).exists():
        return Response(
            {'error': 'A user with this phone number already exists.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    requested_role = serializer.validated_data.get('role')

    if staff_user.pk == user.pk and (
        'role' in serializer.validated_data
        or 'is_active' in serializer.validated_data
    ):
        return Response(
            {'error': 'You cannot change your own role or active status.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if requested_role is not None and requested_role not in COMPANY_STAFF_ROLES:
        return Response(
            {'error': 'Invalid company staff role.'},
            status=status.HTTP_400_BAD_REQUEST
        )

    if 'password' in request.data:
        password = request.data.get('password')

        if not password or not isinstance(password, str):
            return Response(
                {'error': 'password cannot be empty.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            validate_password(password, staff_user)
        except DjangoValidationError as exc:
            return Response(
                {'error': ' '.join(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST
            )

        staff_user.set_password(password)

    with transaction.atomic():
        serializer.save()

        if 'password' in request.data:
            staff_user.save(update_fields=['password'])

    return Response(
        CompanyStaffSerializer(staff_user).data,
        status=status.HTTP_200_OK
    )


class DeleteAccountThrottle(UserRateThrottle):
    # Stops password guessing from a session left open on a shared phone.
    # Own scope, so ordinary API calls don't use up these 5 tries.
    scope = 'delete_account'


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([DeleteAccountThrottle])
def delete_account(request):
    """Close a passenger's own account. Bookings, payments and parcels stay
    for the companies' books, so the row is anonymised, not deleted."""
    user = request.user
    if user.role != 'passenger' or user.is_superuser:
        return Response(
            {'error': 'Staff and driver accounts are closed by your company manager.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    password = request.data.get('password')
    if not isinstance(password, str) or not user.check_password(password):
        return Response(
            {'error': 'That password is wrong. Enter the password you sign in with.'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    from bookings.models import Booking
    from charters.models import CharterRequest
    from deliveries.models import Parcel
    from wallets.models import Wallet

    with transaction.atomic():
        user = CustomUser.objects.select_for_update().get(pk=user.pk)
        wallet = Wallet.objects.select_for_update().filter(user=user).first()
        blockers = []
        if wallet and (wallet.available_balance > 0 or wallet.held_balance > 0):
            blockers.append(
                f'you still have KES {wallet.available_balance + wallet.held_balance:,.0f} '
                'in your wallet. Withdraw or use it first'
            )
        if Booking.objects.filter(user=user, status__in=['pending', 'confirmed']).exists():
            blockers.append('you have a booking that is not finished. Cancel it or complete the trip first')
        if Parcel.objects.filter(sender=user, status__in=['pending_payment', 'paid', 'picked_up']).exists():
            blockers.append('you have a parcel on its way. Wait until it is delivered or cancel it first')
        if CharterRequest.objects.filter(
            passenger=user, status__in=['requested', 'quoted', 'confirmed'],
        ).exists():
            blockers.append('you have an open bus hire. Cancel it or wait until it is completed first')
        if blockers:
            return Response(
                {'error': 'We cannot close your account yet: ' + '; '.join(blockers) + '.'},
                status=status.HTTP_409_CONFLICT,
            )

        # Random suffix: a sign-up can't pre-claim this name and block the close.
        user.username = f'deleted_{user.pk}_{uuid.uuid4().hex[:12]}'
        user.first_name = ''
        user.last_name = ''
        user.email = ''
        user.phone_number = None
        user.location = None
        user.is_active = False
        user.set_unusable_password()
        user.save()

    logout(request)
    return Response({'message': 'Your account is closed and your personal details are removed.'})
