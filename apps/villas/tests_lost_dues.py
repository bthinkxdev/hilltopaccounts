"""The Admin can mark a moved-out tenant's unpaid rent as lost. It is final: the bill leaves every pending / overdue / outstanding
figure and list, and is shown nowhere afterwards."""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.urls import NoReverseMatch, reverse

from apps.audit.models import Action, AuditLog
from apps.billing import selectors as bs
from apps.billing.models import Invoice
from apps.billing.services import ensure_rent_invoices, mark_invoice_lost, record_payment
from apps.shared.exceptions import DomainError
from apps.tenancy.services import move_out_tenant
from .tests_villa_stats import LAST_MONTH, RENT, THIS_MONTH, VillaStatsBase


class LostDueTests(VillaStatsBase):
    MOVE_IN = LAST_MONTH

    def setUp(self):
        super().setUp()
        ensure_rent_invoices(villa_ids=[self.villa.pk])
        self.tenant = self.p2.current_tenant
        move_out_tenant(tenant=self.tenant, move_out_date=THIS_MONTH - timedelta(days=1), moved_out_by=self.owner)  # left at the end of last month
        self.bill = Invoice.objects.get(tenant=self.tenant, billing_period_start=LAST_MONTH)
        self.url = reverse('billing:invoice_mark_lost', args=[self.bill.pk])

    def mark(self, reason='Left the country, cannot be reached'):
        self.login('owner')
        return self.client.post(self.url, {'reason': reason, 'next': '/'})

    def pending_rows(self):
        return [r for r in bs.pending_collections(self.villa)['rent'] if r['tenant'].pk == self.tenant.pk]

    def villa_page(self, month):
        return self.client.get(reverse('villas:villa_detail', args=[self.villa.pk]), {'period': 'month', 'year': month.year, 'month': month.month})

    def test_before_it_is_marked_the_moved_out_rent_is_pending(self):
        self.assertEqual([r['balance'] for r in self.pending_rows()], [RENT])

    def test_the_mark_as_lost_button_is_on_the_admins_pages_only(self):
        for name, admin in (('owner', True), ('manager', False)):
            self.login(name)
            r = self.villa_page(LAST_MONTH)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.url in r.content.decode(), admin)

    def test_the_admin_marks_it_lost_and_it_leaves_every_pending_figure(self):
        self.mark()
        self.bill.refresh_from_db()
        self.assertEqual((self.bill.lost_amount, self.bill.lost_by_id), (RENT, self.owner.pk))
        self.assertTrue(AuditLog.objects.filter(action=Action.INVOICE_LOST, object_id=str(self.bill.pk)).exists())
        self.assertEqual(self.pending_rows(), [])                                    # villa pending popup
        self.assertNotIn(self.bill.pk, [i.pk for i in bs.filter_by_status(Invoice.objects.all(), 'overdue')])  # overdue lists and alerts
        self.assertNotIn(self.bill.pk, [i.pk for i in bs.overdue_invoices(Invoice.objects.all())])
        self.assertEqual(bs.invoice_outstanding(self.bill), Decimal('0.00'))
        self.login('owner')
        arrears = self.client.get(reverse('billing:payment_list'), {'tab': 'all', 'period': 'month', 'year': THIS_MONTH.year, 'month': THIS_MONTH.month}).context['arrears_rows']
        self.assertNotIn(self.tenant.pk, [r['tenant'].pk for r in arrears])           # Collections "earlier months unpaid"

    def test_nothing_about_it_is_shown_afterwards(self):
        self.mark()
        self.login('owner')
        self.assertNotContains(self.villa_page(THIS_MONTH), 'Lost dues')
        last = self.villa_page(LAST_MONTH)
        self.assertNotContains(last, 'Lost dues')
        self.assertNotIn(self.tenant.pk, [r['tenant'].pk for r in last.context['rent_rows']])   # the month lists no row for it
        for tab in ('all', 'pending', 'collected'):
            page = self.client.get(reverse('billing:payment_list'), {'tab': tab, 'period': 'month', 'year': LAST_MONTH.year, 'month': LAST_MONTH.month}).context
            self.assertNotIn(self.tenant.pk, [r['tenant'].pk for r in page['collection_rows']])
        self.assertNotContains(self.client.get(reverse('villas:villa_detail', args=[self.villa.pk])), self.url)  # no button either

    def test_the_bill_carries_no_status_label_on_any_page(self):
        self.mark()
        self.login('owner')
        detail = self.client.get(reverse('billing:invoice_detail', args=[self.bill.pk])).content.decode()
        for label in ('>Pending<', '>Lost<', '>Overdue<', 'Partially Paid'):
            self.assertNotIn(label, detail)
        self.assertNotIn('Lost', self.client.get(reverse('billing:invoice_list')).content.decode())
        tenant_page = self.client.get(reverse('tenancy:detail', args=[self.tenant.pk])).content.decode()
        partition_page = self.client.get(reverse('villas:partition_detail', args=[self.p2.pk])).content.decode()
        for html in (tenant_page, partition_page):
            self.assertNotIn('pill--warning">QAR', html)   # no "QAR x due" label for the lost bill
            self.assertNotIn('>Lost<', html)

    def test_outstanding_total_leaves_the_lost_amount_out_and_income_is_untouched(self):
        before = bs.outstanding_amount(Invoice.objects.filter(partition__villa=self.villa))
        self.mark()
        after = bs.outstanding_amount(Invoice.objects.filter(partition__villa=self.villa))
        self.assertEqual(before - after, RENT)
        self.login('owner')
        self.assertEqual(self.villa_page(THIS_MONTH).context['pnl']['income'], Decimal('0.00'))  # nothing counted as income or expense

    def test_a_partly_paid_bill_loses_only_what_is_left_and_keeps_what_was_paid(self):
        record_payment(invoice=self.bill, amount=Decimal('500.00'), method='cash', collected_by=self.owner, collected_at=LAST_MONTH, created_by=self.owner)
        self.mark()
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.lost_amount, RENT - Decimal('500.00'))
        self.login('owner')
        row = next(r for r in self.villa_page(LAST_MONTH).context['rent_rows'] if r['tenant'].pk == self.tenant.pk)
        self.assertEqual((row['status'], row['paid'], row['balance']), ('collected', Decimal('500.00'), Decimal('0.00')))

    def test_only_the_admin_can_mark(self):
        for name in ('manager', 'staff'):
            self.login(name)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.post(self.url, {'reason': 'x'}).status_code, 403)
        with self.assertRaises(PermissionDenied):
            mark_invoice_lost(invoice=self.bill, marked_by=self.manager, reason='x')
        self.bill.refresh_from_db()
        self.assertIsNone(self.bill.lost_at)

    def test_a_reason_is_required(self):
        self.mark(reason='')
        self.bill.refresh_from_db()
        self.assertIsNone(self.bill.lost_at)

    def test_only_a_moved_out_tenants_bill_can_be_marked(self):
        active_bill = Invoice.objects.filter(tenant=self.p1.current_tenant, is_cancelled=False).first()
        with self.assertRaises(DomainError):
            mark_invoice_lost(invoice=active_bill, marked_by=self.owner, reason='x')

    def test_it_is_final_no_payment_no_second_mark_no_way_back(self):
        self.mark()
        self.bill.refresh_from_db()
        with self.assertRaises(DomainError):
            record_payment(invoice=self.bill, amount=Decimal('100.00'), method='cash', collected_by=self.owner, collected_at=THIS_MONTH, created_by=self.owner)
        with self.assertRaises(DomainError):
            mark_invoice_lost(invoice=self.bill, marked_by=self.owner, reason='again')
        with self.assertRaises(NoReverseMatch):
            reverse('billing:invoice_reopen_lost', args=[self.bill.pk])
