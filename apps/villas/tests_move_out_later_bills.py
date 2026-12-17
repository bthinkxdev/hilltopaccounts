"""A back-dated move-out cancels the bills already created for months after the move-out month."""
from datetime import timedelta

from apps.billing.models import Invoice
from apps.billing.services import collect_rent, ensure_rent_invoices
from apps.tenancy.services import move_out_tenant
from .tests_villa_stats import LAST_MONTH, RENT, THIS_MONTH, VillaStatsBase


class MoveOutLaterBillsTests(VillaStatsBase):
    MOVE_IN = LAST_MONTH

    def setUp(self):
        super().setUp()
        ensure_rent_invoices(villa_ids=[self.villa.pk])
        self.tenant = self.p2.current_tenant

    def bill(self, month):
        return Invoice.objects.get(tenant=self.tenant, billing_period_start=month)

    def move_out(self, on):
        move_out_tenant(tenant=self.tenant, move_out_date=on, moved_out_by=self.owner)

    def test_the_unpaid_bill_of_the_following_month_is_cancelled(self):
        self.move_out(THIS_MONTH - timedelta(days=1))  # last day of last month, entered now
        self.assertTrue(self.bill(THIS_MONTH).is_cancelled)
        self.assertFalse(self.bill(LAST_MONTH).is_cancelled)  # still owed

    def test_a_move_out_on_the_first_day_keeps_that_months_bill(self):
        self.move_out(THIS_MONTH)
        self.assertFalse(self.bill(THIS_MONTH).is_cancelled)
        self.assertFalse(self.bill(LAST_MONTH).is_cancelled)

    def test_a_later_bill_with_a_payment_on_it_is_left_alone(self):
        collect_rent(partition=self.p2, year=THIS_MONTH.year, month=THIS_MONTH.month, method='cash', collected_by=self.owner, amount=RENT + 100)
        self.move_out(THIS_MONTH - timedelta(days=1))
        self.assertFalse(self.bill(THIS_MONTH).is_cancelled)

    def test_other_tenants_bills_are_not_touched(self):
        others = set(Invoice.objects.exclude(tenant=self.tenant).filter(is_cancelled=False).values_list('pk', flat=True))
        self.move_out(THIS_MONTH - timedelta(days=1))
        self.assertEqual(others, set(Invoice.objects.exclude(tenant=self.tenant).filter(is_cancelled=False).values_list('pk', flat=True)))
