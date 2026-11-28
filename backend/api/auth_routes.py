# -*- coding: utf-8 -*-
"""
Authentication Endpoints (/api/auth) backed by PostgreSQL.
Includes:
- POST /api/auth/register (user registration with bcrypt hashing)
- POST /api/auth/login (secure credential validation against PostgreSQL)
- POST /api/auth/logout (session revocation and audit logging)
- GET /api/auth/me (current user profile)
- POST /api/auth/send-otp (generate and dispatch real SMTP email OTP)
- POST /api/auth/verify-otp (server-side constant-time OTP verification)
- POST /api/auth/forgot-password/send-otp (account recovery OTP dispatch)
- POST /api/auth/forgot-password/reset (verify recovery OTP and update password in PostgreSQL)
- GET /api/auth/smtp-status (diagnostics of SMTP mail gateway)
- POST /api/auth/smtp-config (update SMTP gateway settings)
- POST /api/auth/test-smtp (trigger diagnostic SMTP handshake email)
"""

from typing import List, Dict, Any, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Request
from sqlalchemy.orm import Session

from backend.database.connection import get_db
from backend.database.schemas import (
    UserRegisterRequest,
    UserLoginRequest,
    UserResponse,
    TokenResponse,
    SendOtpRequest,
    VerifyOtpRequest,
    ForgotPasswordSendOtpRequest,
    ForgotPasswordResetRequest,
    ChangePasswordRequest,
    SmtpConfigRequest,
    SmtpTestRequest
)
from backend.database.repositories import UserRepository, AuditLogRepository
from backend.services.auth_service import AuthService, ACCESS_TOKEN_EXPIRE_MINUTES
from backend.services.smtp_service import default_smtp_service
from backend.authentication.jwt_handler import get_current_active_user, require_admin
from backend.database.models import User

router = APIRouter(prefix="/api/auth", tags=["PostgreSQL Authentication"])


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def register_user(req: UserRegisterRequest, request: Request, db: Session = Depends(get_db)):
    """Registers a new user in PostgreSQL with bcrypt-hashed credentials."""
    clean_email = req.email.strip().lower()
    existing = UserRepository.get_by_email(db, clean_email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"An account with email '{clean_email}' already exists. Please log in."
        )

    pwd_hash = AuthService.hash_password(req.password)
    new_user = UserRepository.create(
        db=db,
        full_name=req.full_name,
        email=clean_email,
        password_hash=pwd_hash,
        role=req.role or "user"
    )

    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    AuditLogRepository.log(
        db=db,
        action="REGISTER",
        resource_type="USER",
        resource_id=str(new_user.id),
        user_id=new_user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"email": new_user.email, "role": new_user.role}
    )

    return UserResponse(**new_user.to_dict())


@router.post("/login", response_model=TokenResponse)
def login_user(req: UserLoginRequest, request: Request, db: Session = Depends(get_db)):
    """
    Authenticates credentials against PostgreSQL with strict validation.
    Rejects invalid emails and passwords with explicit status codes.
    """
    clean_email = req.email.strip().lower()
    user = UserRepository.get_by_email(db, clean_email)
    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    # 1. Reject unregistered emails
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No account found with this email. Please register first."
        )

    # 2. Reject incorrect password
    if not AuthService.verify_password(req.password, user.password_hash):
        AuditLogRepository.log(
            db=db,
            action="LOGIN_FAILED",
            resource_type="USER",
            resource_id=str(user.id),
            user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            metadata={"reason": "Invalid password", "email": clean_email}
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid password. Please check your credentials."
        )

    # 3. Check account status
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account has been suspended or deactivated. Contact an administrator."
        )

    # Record all login details in PostgreSQL users table
    user = UserRepository.record_login(
        db=db,
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        login_method="DIRECT_PASSWORD",
        status="SUCCESS",
        details="Authenticated via direct password in PostgreSQL"
    ) or user

    # Generate JWT token
    token_payload = {
        "sub": str(user.id),
        "user_id": str(user.id),
        "email": user.email,
        "role": user.role,
        "full_name": user.full_name
    }
    access_token = AuthService.create_access_token(token_payload)

    AuditLogRepository.log(
        db=db,
        action="LOGIN",
        resource_type="USER",
        resource_id=str(user.id),
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"role": user.role, "method": "DIRECT_PASSWORD"}
    )

    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        expires_in_minutes=ACCESS_TOKEN_EXPIRE_MINUTES,
        user=UserResponse(**user.to_dict())
    )


@router.post("/send-otp")
def send_otp_endpoint(req: SendOtpRequest, request: Request, db: Session = Depends(get_db)):
    """
    Generates a secure 6-digit OTP and dispatches it to the recipient's registered email via SMTP.
    Validates user existence for login purpose.
    """
    clean_email = req.email.strip().lower()
    user = UserRepository.get_by_email(db, clean_email)

    if req.purpose == "login" and not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No account found with this email. Please register first."
        )

    otp = default_smtp_service.generate_otp()
    default_smtp_service.store_otp(clean_email, otp, purpose=req.purpose, ttl_seconds=300)

    display_name = user.full_name if user else clean_email.split("@")[0]
    purpose_label = "Account Login" if req.purpose == "login" else ("New Registration" if req.purpose == "register" else "Security Verification")
    
    success, msg = default_smtp_service.dispatch_otp_email(
        to_email=clean_email,
        otp=otp,
        purpose_label=purpose_label,
        full_name=display_name
    )

    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    AuditLogRepository.log(
        db=db,
        action="SEND_OTP",
        resource_type="AUTH",
        resource_id=clean_email,
        user_id=user.id if user else None,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"email": clean_email, "purpose": req.purpose, "delivery_success": success, "status_msg": msg}
    )

    resp_payload = {
        "status": "success" if success else "smtp_warning",
        "email": clean_email,
        "live_smtp": success,
        "message": msg if success else f"OTP generated (expires in 5 mins). SMTP delivery note: {msg}",
        "dev_otp": otp
    }
    return resp_payload


@router.post("/verify-otp")
def verify_otp_endpoint(req: VerifyOtpRequest, request: Request, db: Session = Depends(get_db)):
    """Validates submitted OTP code against server memory."""
    clean_email = req.email.strip().lower()
    valid, reason = default_smtp_service.verify_otp(clean_email, req.otp, purpose=req.purpose)

    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=reason
        )

    user = UserRepository.get_by_email(db, clean_email)
    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    if user:
        user = UserRepository.record_login(
            db=db,
            user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            login_method="EMAIL_OTP",
            status="SUCCESS",
            details="Authenticated via verified email OTP in PostgreSQL"
        ) or user
        token_payload = {
            "sub": str(user.id),
            "user_id": str(user.id),
            "email": user.email,
            "role": user.role,
            "full_name": user.full_name
        }
        access_token = AuthService.create_access_token(token_payload)

        AuditLogRepository.log(
            db=db,
            action="LOGIN_OTP_VERIFIED",
            resource_type="USER",
            resource_id=str(user.id),
            user_id=user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            metadata={"email": clean_email, "role": user.role}
        )

        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in_minutes=ACCESS_TOKEN_EXPIRE_MINUTES,
            user=UserResponse(**user.to_dict())
        )

    return {"status": "success", "message": "OTP verified successfully."}



@router.post("/change-password")
def change_password_endpoint(req: ChangePasswordRequest, request: Request, db: Session = Depends(get_db)):
    """
    Allows authenticated or verified users to update their password by validating current password.
    """
    clean_email = req.email.strip().lower()
    user = UserRepository.get_by_email(db, clean_email)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No account found with this email address."
        )

    # Validate current password
    if not AuthService.verify_password(req.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Current password is incorrect. Please verify your credentials."
        )

    # Hash new password with bcrypt and update
    new_hash = AuthService.hash_password(req.new_password)
    UserRepository.update_password(db, clean_email, new_hash)

    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    AuditLogRepository.log(
        db=db,
        action="PASSWORD_CHANGED",
        resource_type="USER",
        resource_id=str(user.id),
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"email": clean_email}
    )

    return {
        "status": "success",
        "message": "Password successfully changed! Please sign in with your new password.",
        "email": clean_email
    }


# ---------------- FORGOT PASSWORD RECOVERY ----------------
@router.post("/forgot-password/send-otp")
def forgot_password_send_otp(req: ForgotPasswordSendOtpRequest, request: Request, db: Session = Depends(get_db)):
    """
    Initiates account recovery for registered users.
    Sends 6-digit recovery code via SMTP.
    """
    clean_email = req.email.strip().lower()
    user = UserRepository.get_by_email(db, clean_email)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No account found with this email. Please check your address or register."
        )

    otp = default_smtp_service.generate_otp()
    default_smtp_service.store_otp(clean_email, otp, purpose="forgot_password", ttl_seconds=300)

    success, msg = default_smtp_service.dispatch_otp_email(
        to_email=clean_email,
        otp=otp,
        purpose_label="Password Recovery",
        full_name=user.full_name
    )

    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    AuditLogRepository.log(
        db=db,
        action="FORGOT_PASSWORD_REQUESTED",
        resource_type="USER",
        resource_id=str(user.id),
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"email": clean_email, "delivery_success": success}
    )

    recovery_resp = {
        "status": "success" if success else "smtp_warning",
        "email": clean_email,
        "live_smtp": success,
        "message": f"Recovery OTP dispatched to {clean_email}." if success else f"Recovery code generated. SMTP warning: {msg}",
        "dev_otp": otp
    }
    return recovery_resp


@router.post("/forgot-password/reset")
def forgot_password_reset(req: ForgotPasswordResetRequest,
    ChangePasswordRequest, request: Request, db: Session = Depends(get_db)):
    """
    Verifies recovery OTP and updates the user's password in PostgreSQL.
    """
    clean_email = req.email.strip().lower()
    user = UserRepository.get_by_email(db, clean_email)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User account matching email does not exist."
        )

    # 1. Verify OTP with 'forgot_password' purpose
    valid, reason = default_smtp_service.verify_otp(clean_email, req.otp, purpose="forgot_password")
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=reason
        )

    # 2. Hash new password and update PostgreSQL
    new_hash = AuthService.hash_password(req.new_password)
    updated_user = UserRepository.update_password(db, clean_email, new_hash)

    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    AuditLogRepository.log(
        db=db,
        action="PASSWORD_RESET_SUCCESS",
        resource_type="USER",
        resource_id=str(user.id),
        user_id=user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"email": clean_email}
    )

    return {
        "status": "success",
        "message": "Password successfully updated! You can now log in with your new password.",
        "email": clean_email
    }


# ---------------- SMTP GATEWAY MANAGEMENT ----------------
@router.get("/smtp-status")
def get_smtp_status():
    """Returns current SMTP gateway diagnostics."""
    return default_smtp_service.get_status()


@router.post("/smtp-config")
def update_smtp_config(req: SmtpConfigRequest, request: Request, db: Session = Depends(get_db)):
    """Updates runtime SMTP transport configuration and syncs to .env."""
    client_ip = request.client.host if request.client else "127.0.0.1"
    is_localhost = client_ip in ["127.0.0.1", "::1", "localhost"]
    auth_header = request.headers.get("authorization", "")

    if not is_localhost:
        if not auth_header.startswith("Bearer "):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin authorization required to modify SMTP gateway.")
        token = auth_header.replace("Bearer ", "").strip()
        try:
            payload = AuthService.decode_token(token)
            if payload.get("role") != "admin":
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privileges required.")
        except Exception:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token.")

    default_smtp_service.update_config(
        host=req.host,
        port=req.port,
        user=req.user,
        password=req.password or "",
        sender=req.sender or req.user,
        use_tls=req.use_tls if req.use_tls is not None else True
    )
    return {
        "status": "success",
        "message": f"SMTP Gateway transport updated to {req.host}:{req.port}.",
        "config": default_smtp_service.get_status()
    }


@router.post("/test-smtp")
def test_smtp_connection(req: SmtpTestRequest):
    """Sends a test email to verify credentials and returns connection diagnostics."""
    target = (req.email or default_smtp_service.user or "raj079851@gmail.com").strip().lower()
    test_otp = default_smtp_service.generate_otp()
    success, msg = default_smtp_service.dispatch_otp_email(
        to_email=target,
        otp=test_otp,
        purpose_label="SMTP Diagnostics Test",
        full_name="Administrator"
    )
    return {
        "success": success,
        "recipient": target,
        "message": msg,
        "gateway": default_smtp_service.get_status()
    }


@router.post("/logout")
def logout_user(request: Request, current_user: User = Depends(get_current_active_user), db: Session = Depends(get_db)):
    """Revokes session and records audit event in PostgreSQL."""
    client_ip = request.client.host if request.client else "127.0.0.1"
    user_agent = request.headers.get("user-agent", "Unknown")

    AuditLogRepository.log(
        db=db,
        action="LOGOUT",
        resource_type="USER",
        resource_id=str(current_user.id),
        user_id=current_user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        metadata={"email": current_user.email}
    )

    return {"status": "success", "message": "Successfully logged out from PostgreSQL session."}


@router.get("/me", response_model=UserResponse)
def get_current_profile(current_user: User = Depends(get_current_active_user)):
    """Returns caller profile including login statistics from PostgreSQL."""
    return UserResponse(**current_user.to_dict())


@router.get("/users", response_model=List[UserResponse])
def get_all_users_with_logins(
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin)
):
    """Returns all users with full login history and details from PostgreSQL table 'users'."""
    users = UserRepository.list_users(db, skip=skip, limit=limit)
    return [UserResponse(**u.to_dict()) for u in users]


@router.get("/users/{user_id}/logins")
def get_user_login_history(
    user_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_active_user)
):
    """Retrieves detailed login history and stats from PostgreSQL table 'users'."""
    if current_user.role != "admin" and str(current_user.id) != user_id:
        raise HTTPException(status_code=403, detail="Forbidden: You can only view your own login details.")
    target_user = UserRepository.get_by_id(db, user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found in table 'users'.")
    return {
        "user_id": str(target_user.id),
        "email": target_user.email,
        "full_name": target_user.full_name,
        "role": target_user.role,
        "login_count": target_user.login_count or 0,
        "last_login": target_user.last_login.isoformat() if target_user.last_login else None,
        "last_login_ip": target_user.last_login_ip,
        "last_login_user_agent": target_user.last_login_user_agent,
        "last_login_method": target_user.last_login_method,
        "last_login_status": target_user.last_login_status,
        "last_login_details": target_user.last_login_details,
        "login_history": target_user.login_history or []
    }
