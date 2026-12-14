"""The financial summary export lists every expense behind the Staff / Admin expense totals (PDF template and CSV rows)."""
from decimal import Decimal

from django.template.loader import render_to_string
from django.urls import reverse

from apps.expenses.models import AssignedTo, Expense
from apps.expenses.services import create_expense, get_or_create_category
from .tests_villa_stats import THIS_MONTH, VillaStatsBase


class ExportExpenseDetailTests(VillaStatsBase):

    def make(self, amount, assigned_to, note):
        return create_expense(villa=self.villa, category=get_or_create_category(name='Gas'), amount=amount, date=THIS_MONTH, created_by=self.owner, description=note, assigned_to=assigned_to)

    def data(self):
        from apps.dashboard.views import _get_financial_export_data
        from django.test import RequestFactory
        request = RequestFactory().get('/', {'villa': self.villa.pk})
        request.user = self.owner
        request.session = {}
        return _get_financial_export_data(request)

    def test_lists_admin_and_staff_expenses_with_totals_that_add_up_to_the_expense_total(self):
        self.make(Decimal('300.00'), AssignedTo.OWNER, 'admin item')
        self.make(Decimal('120.00'), AssignedTo.STAFF, 'staff item')
        data = self.data()
        groups = {g['label']: g for g in data['expense_groups']}
        self.assertEqual(groups['Admin Expenses']['total'], Decimal('300.00'))
        self.assertEqual(groups['Staff Expenses']['total'], Decimal('120.00'))
        self.assertEqual([x['description'] for x in groups['Admin Expenses']['rows']], ['admin item'])
        self.assertEqual([x['description'] for x in groups['Staff Expenses']['rows']], ['staff item'])
        self.assertEqual(groups['Admin Expenses']['total'] + groups['Staff Expenses']['total'], data['exp_tot'])
        html = render_to_string('reports/financial_summary_pdf.html', data)
        for text in ('Admin Expenses — Detailed List', 'Staff Expenses — Detailed List', 'admin item', 'staff item', 'Gas'):
            self.assertIn(text, html)

    def test_a_cancelled_expense_is_not_listed(self):
        e = self.make(Decimal('50.00'), AssignedTo.OWNER, 'gone')
        Expense.objects.filter(pk=e.pk).update(status=Expense.Status.CANCELLED)
        self.assertEqual(sum(len(g['rows']) for g in self.data()['expense_groups']), 0)

    def test_the_csv_carries_the_same_detail(self):
        self.login('owner')
        self.make(Decimal('300.00'), AssignedTo.OWNER, 'admin item')
        body = self.client.get(reverse('dashboard:export_financials_csv'), {'villa': self.villa.pk}).content.decode('utf-8')
        self.assertIn('ADMIN EXPENSES - DETAILS', body)
        self.assertIn('admin item', body)
