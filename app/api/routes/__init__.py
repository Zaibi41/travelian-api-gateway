from fastapi import APIRouter, Depends

from app.core.modules import module_guard

from app.api.routes.admin_announcements import router as admin_announcements_router
from app.api.routes.admin_bookings import router as admin_bookings_router
from app.api.routes.admin_dashboard import router as admin_dashboard_router
from app.api.routes.agency_dashboard import router as agency_dashboard_router
from app.api.routes.agency_bookings import router as agency_bookings_router
from app.api.routes.agency_books import admin_router as agency_books_admin_router, router as agency_books_router
from app.api.routes.agency_pricing import router as agency_pricing_router
from app.api.routes.agency_logo import router as agency_logo_router
from app.api.routes.agency_reports import router as agency_reports_router
from app.api.routes.agency_staff import router as agency_staff_router
from app.api.routes.agency_deposits import router as agency_deposits_router
from app.api.routes.agency_wallet import router as agency_wallet_router
from app.api.routes.admin_deposits import router as admin_deposits_router
from app.api.routes.admin_notifications import router as admin_notifications_router
from app.api.routes.admin_uploads import router as admin_uploads_router
from app.api.routes.admin_users import router as admin_users_router
from app.api.routes.agency_admin import router as agency_admin_router
from app.api.routes.agencies import router as agencies_router
from app.api.routes.agency_applications import router as agency_applications_router
from app.api.routes.agency_integrations import router as agency_integrations_router
from app.api.routes.auth_sessions import router as auth_sessions_router
from app.api.routes.blog import public_router as public_blog_router, router as blog_router
from app.api.routes.finance import router as finance_router
from app.api.routes.customer_board import router as customer_board_router
from app.api.routes.customer_links import public_router as public_trip_router, router as customer_links_router
from app.api.routes.finance_ops import booking_router as finance_ops_booking_router, router as finance_ops_router
from app.api.routes.flight_operations import router as flight_operations_router
from app.api.routes.flight_pricing import router as flight_pricing_router
from app.api.routes.suppliers import router as suppliers_router
from app.api.routes.system_settings import router as system_settings_router
from app.api.routes.group_holds import router as group_holds_router
from app.api.routes.group_ticketing import router as group_ticketing_router
from app.api.routes.hotels import router as hotels_router
from app.api.routes.identity import router as identity_router
from app.api.routes.integration_group_ticketing import (
    router as integration_group_ticketing_router,
)
from app.api.routes.integration_search import router as integration_search_router
from app.api.routes.live_ticketing import router as live_ticketing_router
from app.api.routes.hotelbeds_supplier import router as hotelbeds_supplier_router
from app.api.routes.ratehawk_supplier import router as ratehawk_supplier_router
from app.api.routes.sooperfare_supplier import router as sooperfare_supplier_router
from app.api.routes.logos import router as logos_router
from app.api.routes.operations import router as operations_router
from app.api.routes.payment_accounts import finance_router as finance_payment_accounts_router
from app.api.routes.payment_accounts import router as payment_accounts_router
from app.api.routes.public import router as public_router
from app.api.routes.pnr_converter import router as pnr_converter_router
from app.api.routes.quotations import public_router as public_quotations_router, router as quotations_router
from app.api.routes.public_payments import router as public_payments_router
from app.api.routes.ses_webhook import router as ses_webhook_router
from app.api.routes.site import public_router as public_site_router, router as site_router
from app.api.routes.ticket_names import preview_router as ticket_names_preview_router, router as ticket_names_router
from app.api.routes.archive import router as archive_router
from app.api.routes.saved_people import booking_router as saved_people_booking_router
from app.api.routes.saved_people import router as saved_people_router, travelers_router as saved_travelers_router

# Module access per role (Users > Roles) on the admin paths in app.core.modules.PATH_MODULES; other paths pass.
router = APIRouter(dependencies=[Depends(module_guard)])
router.include_router(operations_router)
router.include_router(ses_webhook_router)
router.include_router(identity_router)
router.include_router(live_ticketing_router)
router.include_router(group_holds_router)
router.include_router(group_ticketing_router)
router.include_router(hotels_router)
router.include_router(ratehawk_supplier_router)
router.include_router(hotelbeds_supplier_router)
router.include_router(sooperfare_supplier_router)

router.include_router(agency_applications_router)

# Before agencies_router: its /admin/agencies/{agency_id} would otherwise match /admin/agencies/list.
router.include_router(agency_admin_router)
router.include_router(agency_pricing_router)
router.include_router(agencies_router)

router.include_router(auth_sessions_router)

router.include_router(agency_integrations_router)

router.include_router(integration_group_ticketing_router)
router.include_router(integration_search_router)

router.include_router(admin_users_router)

router.include_router(admin_dashboard_router)
router.include_router(agency_dashboard_router)
router.include_router(agency_bookings_router)
router.include_router(agency_logo_router)
router.include_router(agency_wallet_router)
router.include_router(agency_books_router)
router.include_router(agency_books_admin_router)
router.include_router(agency_deposits_router)
router.include_router(agency_staff_router)
router.include_router(agency_reports_router)

router.include_router(admin_bookings_router)
router.include_router(archive_router)
router.include_router(flight_operations_router)
router.include_router(flight_pricing_router)
router.include_router(suppliers_router)
router.include_router(system_settings_router)
router.include_router(saved_people_router)
router.include_router(customer_board_router)
router.include_router(customer_links_router)
router.include_router(public_trip_router)
router.include_router(ticket_names_router)
router.include_router(ticket_names_preview_router)
router.include_router(saved_travelers_router)
router.include_router(payment_accounts_router)
router.include_router(finance_payment_accounts_router)
router.include_router(finance_router)
router.include_router(finance_ops_router)
router.include_router(admin_deposits_router)
router.include_router(finance_ops_booking_router)
router.include_router(public_payments_router)
router.include_router(saved_people_booking_router)
router.include_router(logos_router)
router.include_router(public_router)
router.include_router(quotations_router)
router.include_router(public_quotations_router)
router.include_router(pnr_converter_router)
router.include_router(admin_notifications_router)
router.include_router(admin_uploads_router)
router.include_router(admin_announcements_router)
router.include_router(blog_router)
router.include_router(public_blog_router)
router.include_router(site_router)
router.include_router(public_site_router)
