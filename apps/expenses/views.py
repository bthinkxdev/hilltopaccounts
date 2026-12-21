from datetime import date
from decimal import Decimal
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from apps.accounts import selectors
from apps.shared.exceptions import DomainError
from apps.villas.models import Partition, Villa
from apps.shared.forms import ReasonForm
from apps.shared.pagination import paginate_queryset
from apps.shared.periods import period_context, selected_month_start
from apps.shared.redirects import safe_next
from . import selectors as expense_selectors
from .forms import CancelExpenseForm, ExpenseForm, MarkPaidForm, PayAheadForm, RecurringExpenseForm, ReviseExpenseForm
from .models import AssignedTo, Expense, PaidBy, RecurringExpense
from .selectors import DueBucket
from .services import (cancel_expense, can_pay_expense, restore_expense, create_expense, create_recurring_expense, pay_fixed_expense_ahead, deactivate_recurring_expense, get_or_create_category, mark_expense_paid,
                       revert_expense_payment, revise_unpaid_expense, update_recurring_expense, verify_expense)

def _can_manage_expense(user, expense):
    if expense.villa_id:
        if expense.villa.is_sold:
            return False
        return selectors.can_manage_villa(user, expense.villa)
    return selectors.is_business_manager_of(user, expense.business)

def _expense_total_bar(qs, *, today, status, due, villa_id='', villas=None, staff_id='', staff_users=None, payable=False, scheduled_total=0, selected_villa_ids=None):
    """The figures of the bar pinned under the list: sums over exactly the rows the filters match (every row, not one page),
    for the selected month / year. Only active expenses count as expenses, the same rule as the profit and loss; cancelled and
    reversed rows are totalled apart so they can never inflate a figure."""
    from django.db.models import Count
    live = Q(status=Expense.Status.ACTIVE)
    unpaid = live & Q(paid_on__isnull=True)
    row = qs.order_by().aggregate(
        count=Count('pk'),
        total=Sum('amount', filter=live),
        paid=Sum('amount', filter=live & Q(paid_on__isnull=False)),
        unpaid=Sum('amount', filter=unpaid),
        overdue=Sum('amount', filter=unpaid & Q(due_date__lt=today)),
        overdue_count=Count('pk', filter=unpaid & Q(due_date__lt=today)),
        to_verify=Sum('amount', filter=live & Q(paid_on__isnull=False, verified_at__isnull=True)),
        staff=Sum('amount', filter=live & Q(assigned_to=AssignedTo.STAFF)),
        owner=Sum('amount', filter=live & Q(assigned_to=AssignedTo.OWNER)),
        inactive=Sum('amount', filter=~live),
        inactive_count=Count('pk', filter=~live),
    )
    zero = Decimal('0.00')
    bar = {k: (v or zero) if k not in ('count', 'overdue_count', 'inactive_count') else v for k, v in row.items()}
    bar['kind'] = 'inactive' if status in (Expense.Status.CANCELLED, Expense.Status.REVERSED) else 'active'
    bar['scheduled'] = scheduled_total or zero
    bar['status_label'] = dict(Expense.Status.choices).get(status, '')

    summary = []
    if selected_villa_ids:
        if len(selected_villa_ids) == 1:
            summary.append(next((v.name for v in villas if str(v.pk) == selected_villa_ids[0]), 'one villa'))
        else:
            summary.append(f'{len(selected_villa_ids)} villas')
    elif villa_id and str(villa_id).isdigit():
        summary.append(next((v.name for v in villas if str(v.pk) == str(villa_id)), 'one villa'))
    if due in dict(DueBucket.FILTER_CHOICES):
        summary.append(dict(DueBucket.FILTER_CHOICES)[due])
    if status != Expense.Status.ACTIVE:
        summary.append(bar['status_label'] or 'All statuses')
    if staff_id == PaidBy.STAFF:
        summary.append('Staff expenses')
    elif staff_id == PaidBy.OWNER:
        summary.append('Admin expenses')
    elif staff_id.isdigit():
        person = next((u for u in staff_users if str(u.pk) == staff_id), None)
        summary.append(person.get_full_name() or person.username if person else 'one person')
    if payable:
        summary.append('Payable from cash')
    return bar, summary

@login_required
def expense_list(request):
    today = date.today()
    raw_month = request.GET.get('month', '')
    if '-' in str(raw_month):
        try:
            y, m = str(raw_month).split('-')
            get_params = request.GET.copy()
            get_params['year'] = y
            get_params['month'] = str(int(m))
            get_params['period'] = 'month'
            request.GET = get_params
        except Exception:
            pass

    period = period_context(request, today, allow_future=True)
    if request.GET.get('period') == 'all':
        # All time: e.g. the dashboard's "Overdue expenses" count covers every month, so its list must too.
        period.update(period='all', period_label='All time', period_start=date(2000, 1, 1), period_end=date(today.year + 10, 12, 31))
    period['allow_all_period'] = True
    start, end = period['period_start'], period['period_end']
    if period['period'] == 'month':
        from .services import ensure_fixed_expenses
        ensure_fixed_expenses(villa_ids=list(selectors.villas_visible_to(request.user).filter(is_sold=False).values_list('pk', flat=True)), year=period['year'], month=period['month'])

    visible = selectors.expenses_visible_to(request.user)
    qs = visible.select_related('business', 'villa', 'partition', 'category', 'paid_by_user').filter(date__gte=start, date__lte=end)
    selected_villa_ids = [v for v in request.GET.getlist('villa') if v.isdigit()]
    villa_id = selected_villa_ids[0] if len(selected_villa_ids) == 1 else ''
    if selected_villa_ids:
        qs = qs.filter(villa_id__in=selected_villa_ids)
    status = request.GET.get('status', Expense.Status.ACTIVE)
    if status:
        qs = qs.filter(status=status)
    due = request.GET.get('due', '')
    # A payment state (overdue / outstanding / paid…) only describes active rows, so it must not empty a Cancelled or Reversed list.
    if due in dict(DueBucket.CHOICES) and status not in (Expense.Status.CANCELLED, Expense.Status.REVERSED):
        qs = expense_selectors.filter_by_due_bucket(qs, due, today)
    staff_id = request.GET.get('staff', '').strip() or request.GET.get('paid_by', '').strip()
    if staff_id.isdigit():
        uid = int(staff_id)
        qs = qs.filter(Q(paid_by_user_id=uid) | Q(created_by_id=uid))
    elif staff_id in (PaidBy.STAFF, PaidBy.OWNER):
        qs = qs.filter(assigned_to=staff_id)  # "Staff Expenses" / "Admin Expenses": who it is assigned to
    payable = request.GET.get('payable') == '1'
    if payable:
        # Bills staff may pay from collected cash (the dashboard's "Staff bills due"): not auto-debits, not villa rent.
        qs = qs.exclude(recurring__auto_debit=True).exclude(category__name__iregex=selectors.LANDLORD_RENT_REGEX)

    summary_base = visible.filter(date__gte=start, date__lte=end)
    if selected_villa_ids:
        summary_base = summary_base.filter(villa_id__in=selected_villa_ids)
    if staff_id.isdigit():
        summary_base = summary_base.filter(Q(paid_by_user_id=int(staff_id)) | Q(created_by_id=int(staff_id)))
    elif staff_id in (PaidBy.STAFF, PaidBy.OWNER):
        summary_base = summary_base.filter(assigned_to=staff_id)

    page_obj = paginate_queryset(request, qs.order_by('due_date', '-created_at', '-id') if due in (DueBucket.UNPAID, DueBucket.OVERDUE, DueBucket.TODAY, DueBucket.UPCOMING) else qs.order_by('-created_at', '-id'))
    scope = selectors.ManageScope(request.user)
    is_field_staff = selectors.is_field_staff(request.user)
    for expense in page_obj:
        expense.due_state = expense_selectors.due_state(expense, today)
        expense.can_manage = scope.can_manage_villa(expense.villa_id, expense.business_id) if expense.villa_id else scope.is_admin(expense.business_id)
        expense.can_pay = scope.can_pay_expense(expense)
        expense.can_verify = scope.can_verify_expense(expense)
        expense.can_revert_payment = scope.can_revert_expense_payment(expense)
        expense.can_restore = scope.can_restore_expense(expense)
        expense.can_edit = expense.can_manage and expense.status == 'active' and expense.paid_on is None and not (is_field_staff and expense.assigned_to == AssignedTo.OWNER)

    User = get_user_model()
    if request.user.is_owner:
        staff_users = list(User.objects.filter(is_active=True, is_owner=False).exclude(username='system').order_by('first_name', 'username'))
    else:
        staff_users = [request.user]

    villas = selectors.villas_visible_to(request.user).filter(is_archived=False, is_sold=False).select_related('business')
    has_filters = bool(selected_villa_ids or (due in dict(DueBucket.CHOICES)) or ('status' in request.GET and status != Expense.Status.ACTIVE) or staff_id or payable)

    keep = []
    for vid in selected_villa_ids:
        keep.append(('villa', vid))
    if due in dict(DueBucket.CHOICES):
        keep.append(('due', due))
    if status and status != Expense.Status.ACTIVE:
        keep.append(('status', status))
    if staff_id:
        keep.append(('staff', staff_id))
    if payable:
        keep.append(('payable', '1'))

    # A monthly repeated expense is only recorded when its month begins, so a later month would look empty here. Show what is
    # scheduled for it instead (read-only: nothing is created until it is paid ahead or the month starts).
    scheduled = []
    if period['period'] == 'month' and (period['year'], period['month']) > (today.year, today.month) and status == Expense.Status.ACTIVE and not (due or staff_id or payable):
        for villa in (villas.filter(pk__in=selected_villa_ids) if selected_villa_ids else villas):
            rows, _ = expense_selectors.fixed_expense_checklist(villa, period['year'], period['month'], today)
            can_pay = scope.can_manage_villa(villa.pk, villa.business_id)
            scheduled += [{'villa': villa, 'template': r['template'], 'amount': r['amount'], 'due_date': r['due_date'], 'can_pay': can_pay} for r in rows if r['status'] == expense_selectors.FixedStatus.NOT_CREATED]

    totals_bar, filter_summary = _expense_total_bar(qs, today=today, status=status, due=due, villa_id=villa_id, villas=villas, staff_id=staff_id, staff_users=staff_users, payable=payable, scheduled_total=sum((s['amount'] for s in scheduled), 0), selected_villa_ids=selected_villa_ids)

    context = {
        'totals_bar': totals_bar,
        'filter_summary': filter_summary,
        'scheduled': scheduled,
        'scheduled_total': sum((s['amount'] for s in scheduled), 0),
        'page_obj': page_obj,
        'status': status,
        'due': due,
        'paid_by': staff_id,
        'selected_staff': staff_id,
        'staff_users': staff_users,
        'due_choices': DueBucket.FILTER_CHOICES,
        'is_field_staff': is_field_staff,
        'villas': villas,
        'selected_villa': villa_id,
        'selected_villa_ids': selected_villa_ids,
        'has_filters': has_filters,
        'summary': expense_selectors.due_summary(summary_base, today),
        'can_add': selectors.manageable_villas(request.user).filter(is_archived=False, is_sold=False).exists(),
        'breadcrumbs': [('Expenses', None)],
        'keep': keep,
        **period,
    }
    return render(request, 'expenses/list.html', context)

def _expense_form_context(request, form, villa_pk, visible_expenses):
    partition = request.GET.get('partition')
    cancel_url = reverse('villas:partition_detail', args=[partition]) if partition else (reverse('villas:villa_detail', args=[villa_pk]) if villa_pk else reverse('expenses:list'))
    return {'form': form, 'title': 'Add Expense', 'cancel_url': cancel_url, 'expense_form': True, 'expense_names': expense_selectors.used_expense_names(visible_expenses), 'suggest_url': reverse('expenses:suggest')}

def _create_monthly(request, form, data, villa_pk, visible_expenses):
    """The 'Monthly repeated' choice of the add-expense form: sets up a fixed monthly expense of the villa, starting
    with the month of the chosen date; earlier months are never touched."""
    villa, start = data['villa'], data['date']
    category = get_or_create_category(name=data['name'])
    if RecurringExpense.objects.filter(villa=villa, category=category).exists():
        form.add_error('name', f'{category.name} is already a monthly expense of this villa — edit it on the villa page instead.')
    else:
        try:
            create_recurring_expense(villa=villa, category=category, amount=data['amount'], due_day=min(start.day, 28), auto_debit=data.get('auto_debit', False), assigned_to=data.get('assigned_to'), start_period=start, created_by=request.user)
        except (PermissionDenied, DomainError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, f'Monthly expense “{category.name}” added to {villa.name} from {start:%B %Y}.')
            return redirect(reverse('villas:villa_detail', args=[villa.pk]) + f'?period=month&year={start.year}&month={start.month}#fixed-expenses')
    return render(request, 'components/form_page.html', _expense_form_context(request, form, villa_pk, visible_expenses))

@login_required
def expense_create(request, villa_pk=None):
    if villa_pk is not None:
        villa = get_object_or_404(selectors.villas_visible_to(request.user), pk=villa_pk)
        if villa.is_sold:
            messages.info(request, 'This villa has been sold. No expenses can be added.')
            return redirect('villas:villa_detail', pk=villa.pk)
        if selectors.is_field_staff(request.user) and (villa.is_archived or villa.business.is_archived):
            messages.info(request, 'This villa has been archived.')
            return redirect('villas:villa_list')
    partition_id = request.GET.get('partition')
    if partition_id and partition_id.isdigit():
        partition = Partition.objects.filter(pk=partition_id).select_related('villa').first()
        if partition and partition.villa.is_sold:
            messages.info(request, 'This villa has been sold. No expenses can be added.')
            return redirect('villas:villa_detail', pk=partition.villa.pk)
    manageable = selectors.manageable_villas(request.user).filter(is_sold=False)
    if not request.user.is_owner:
        manageable = manageable.filter(is_archived=False)
    if not manageable.exists():
        if selectors.is_field_staff(request.user) and Villa.objects.filter(staff_assignments__user=request.user).exists():
            messages.info(request, 'This villa has been archived.')
            return redirect('villas:villa_list')
        raise PermissionDenied('You are not authorized to add expenses.')
    preselected = request.GET.get('villa') or villa_pk
    visible_expenses = selectors.expenses_visible_to(request.user)
    if request.method == 'POST':
        form = ExpenseForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            data = form.cleaned_data
            if data.pop('frequency') == 'monthly':
                return _create_monthly(request, form, data, villa_pk, visible_expenses)
            data.pop('auto_debit', None)
            paid = data.pop('mark_paid')
            category = get_or_create_category(name=data.pop('name'))
            if paid:
                data['paid_on'] = data['date']
            else:
                data.pop('payment_method', None)
            try:
                expense = create_expense(category=category, created_by=request.user, **data)
            except PermissionDenied as exc:
                form.add_error(None, str(exc))
                return render(request, 'components/form_page.html', _expense_form_context(request, form, villa_pk, visible_expenses))
            messages.success(request, f'{expense.category} — QAR {expense.amount} recorded for {expense.villa.name}.')
            if expense.partition_id:
                return redirect('villas:partition_detail', pk=expense.partition_id)
            if request.POST.get('next') or request.GET.get('next'):
                return redirect(_return_to(request, reverse('expenses:list')))
            return redirect('villas:villa_detail', pk=expense.villa_id) if (villa_pk or request.GET.get('villa')) else redirect('expenses:list')
    else:
        from apps.shared.periods import selected_year_month
        sel_year, sel_month = selected_year_month(request)
        initial = {'assigned_to': AssignedTo.OWNER, 'frequency': 'monthly' if request.GET.get('type') == 'monthly' else 'one_time', 'villa': preselected, 'date': date.today() if (sel_year, sel_month) == (date.today().year, date.today().month) else date(sel_year, sel_month, 1)}
        partition_id = request.GET.get('partition', '')
        if partition_id.isdigit():
            partition = Partition.objects.filter(pk=partition_id, villa__in=manageable).first()
            if partition is not None:
                initial.update(villa=partition.villa_id, partition=partition.pk)
            elif selectors.is_field_staff(request.user) and Partition.objects.filter(villa__staff_assignments__user=request.user, pk=partition_id).exists():
                messages.info(request, 'This villa has been archived.')
                return redirect('villas:villa_list')
        form = ExpenseForm(user=request.user, initial=initial)
    return render(request, 'components/form_page.html', _expense_form_context(request, form, villa_pk, visible_expenses))

@login_required
@require_GET
def expense_suggest(request):
    """Latest amount used under an expense name, scoped to what this user may already see."""
    name = request.GET.get('name', '').strip()
    if not name:
        return JsonResponse({'amount': None})
    villa_id = request.GET.get('villa', '')
    villa = selectors.manageable_villas(request.user).filter(pk=villa_id).first() if villa_id.isdigit() else None
    amount = expense_selectors.latest_amount_for(selectors.expenses_visible_to(request.user), name=name, villa=villa)
    return JsonResponse({'amount': str(amount) if amount is not None else None})

@login_required
def expense_mark_paid(request, pk):
    expense = get_object_or_404(selectors.expenses_visible_to(request.user).select_related('villa', 'business', 'category', 'recurring'), pk=pk)
    if not can_pay_expense(request.user, expense):
        raise PermissionDenied('You cannot settle this expense.')
    if request.method == 'POST':
        form = MarkPaidForm(request.POST)
        if form.is_valid():
            try:
                mark_expense_paid(expense=expense, marked_by=request.user, **form.cleaned_data)
            except DomainError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f'{expense.category} marked as paid.')
                return redirect(_return_to(request, reverse('expenses:list')))
    else:
        form = MarkPaidForm(initial={'paid_on': date.today(), 'payment_method': expense.payment_method or Expense.Method.CASH})
    return render(request, 'components/form_page.html', {'form': form, 'title': f'Mark paid — {expense.category} (QAR {expense.amount})', 'submit_label': 'Mark Paid', 'cancel_url': reverse('expenses:list')})

@login_required
def expense_revert_payment(request, pk):
    """Undo a payment marked by mistake (popup with a mandatory reason). Only the payment is undone, nothing else."""
    expense = get_object_or_404(selectors.expenses_visible_to(request.user).select_related('villa', 'business', 'category', 'recurring', 'paid_by_user'), pk=pk)
    if not selectors.ManageScope(request.user).can_revert_expense_payment(expense):
        raise PermissionDenied('Only the Admin can revert a payment.')
    back = safe_next(request, request.GET.get('next'), reverse('villas:villa_detail', args=[expense.villa_id]) + f'?period=month&year={expense.date.year}&month={expense.date.month}')
    if expense.paid_on is None:
        messages.info(request, 'This expense is not marked paid.')
        return redirect(back)
    if request.method == 'POST':
        form = ReasonForm(request.POST)
        if form.is_valid():
            try:
                revert_expense_payment(expense=expense, reverted_by=request.user, reason=form.cleaned_data['reason'])
            except (DomainError, PermissionDenied) as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f'Payment of {expense.category} (QAR {expense.amount}) reverted — it is unpaid again.')
                return redirect(back)
    else:
        form = ReasonForm()
    payer = expense.paid_by_user.get_full_name() or expense.paid_by_user.username if expense.paid_by_user_id else 'unknown'
    message = (f'This undoes the payment of {expense.category} — QAR {expense.amount} ({expense.villa.name}, {expense.date:%B %Y}) marked paid on {expense.paid_on:%d %b %Y} by {payer}. '
               'The expense goes back to unpaid (and to the side that was expected to pay it); only the payment is removed. Its amount, its month and every other expense stay exactly as they are.'
               + (' It was paid by auto-debit: reverting it switches auto-debit off for this month only, so it will not be paid again by itself; pay it by hand when due. Other months stay automatic.' if expense.auto_debit_resettles else ''))
    return render(request, 'components/confirm_reason.html', {'form': form, 'title': f'Revert payment of {expense.category}?', 'message': message, 'submit_label': 'Revert payment', 'cancel_url': back})

@login_required
def recurring_pay_ahead(request, pk, year, month):
    recurring = get_object_or_404(RecurringExpense.objects.select_related('villa', 'villa__business', 'category'), pk=pk, villa__in=selectors.villas_visible_to(request.user))
    if not 1 <= month <= 12:
        raise Http404
    back = _return_to(request, reverse('villas:villa_detail', args=[recurring.villa_id]) + f'?period=month&year={year}&month={month}#villa-expenses')
    if request.method == 'POST':
        form = PayAheadForm(request.POST, scheduled=recurring.amount)
        if form.is_valid():
            try:
                pay_fixed_expense_ahead(recurring=recurring, year=year, month=month, marked_by=request.user, **form.cleaned_data)
            except (DomainError, PermissionDenied) as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f'{recurring.category} for {date(year, month, 1):%B %Y} paid.')
                return redirect(back)
    else:
        form = PayAheadForm(initial={'amount': recurring.amount, 'paid_on': date.today(), 'payment_method': Expense.Method.CASH}, scheduled=recurring.amount)
    return render(request, 'components/form_page.html', {'form': form, 'title': f'Pay ahead — {recurring.category}, {date(year, month, 1):%B %Y}', 'submit_label': 'Pay', 'cancel_url': back})

@login_required
def expense_cancel(request, pk):
    expense = get_object_or_404(selectors.expenses_visible_to(request.user), pk=pk)
    if not (request.user.is_owner or selectors.is_business_manager_of(request.user, expense.business)):
        raise PermissionDenied('You cannot cancel this expense.')
    monthly = expense.recurring_id is not None
    month_label = f'{expense.period:%B %Y}' if monthly and expense.period else 'this month'
    Form = (lambda *a: CancelExpenseForm(*a, month_label=month_label)) if monthly else ReasonForm
    if request.method == 'POST':
        form = Form(request.POST)
        if form.is_valid():
            forever = monthly and form.cleaned_data.get('scope') == 'forever'
            try:
                cancel_expense(expense=expense, cancelled_by=request.user, reason=form.cleaned_data['reason'], forever=forever)
            except DomainError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f'{expense.category} cancelled from {month_label} onward.' if forever else 'Expense cancelled.')
                return redirect(_return_to(request, reverse('expenses:list')))
    else:
        form = Form()
    return render(request, 'components/confirm_reason.html', {'form': form, 'title': 'Cancel this expense?', 'message': "For an expense that hasn't been relied on yet — it stays on record, excluded from P&L.", 'cancel_url': reverse('expenses:list')})

@login_required
def expense_restore(request, pk):
    expense = get_object_or_404(selectors.expenses_visible_to(request.user), pk=pk)
    if not selectors.ManageScope(request.user).can_restore_expense(expense):
        raise PermissionDenied('You cannot restore this expense.')
    default_back = reverse('villas:villa_detail', args=[expense.villa_id]) if expense.villa_id else reverse('expenses:list')
    back = safe_next(request, request.POST.get('next') or request.GET.get('next'), default_back)
    if request.method == 'POST':
        form = ReasonForm(request.POST)
        if form.is_valid():
            try:
                restore_expense(expense=expense, restored_by=request.user, reason=form.cleaned_data['reason'])
            except DomainError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, 'Expense restored. It is active again and can be edited or paid.')
            return redirect(back)
    else:
        form = ReasonForm()
    return render(request, 'components/confirm_reason.html', {'form': form, 'title': 'Restore this expense?', 'message': "It becomes an active expense again, as it was before it was cancelled, and counts in its month's totals. You can then edit or pay it.", 'cancel_url': back})

@login_required
def expense_revise(request, pk):
    expense = get_object_or_404(selectors.expenses_visible_to(request.user).select_related('villa', 'business', 'category'), pk=pk)
    if not _can_manage_expense(request.user, expense) or (selectors.is_field_staff(request.user) and expense.assigned_to == AssignedTo.OWNER):
        raise PermissionDenied('You cannot edit this expense.')
    back = _return_to(request, reverse('villas:villa_detail', args=[expense.villa_id]) if expense.villa_id else reverse('expenses:list'))
    if request.method == 'POST':
        form = ReviseExpenseForm(request.POST, can_assign=request.user.is_owner)
        if form.is_valid():
            try:
                revise_unpaid_expense(expense=expense, updated_by=request.user, **form.cleaned_data)
            except DomainError as exc:
                form.add_error(None, str(exc))
            else:
                messages.success(request, f'{expense.category} updated to QAR {form.cleaned_data["amount"]}.')
                return redirect(back)
    else:
        form = ReviseExpenseForm(initial={'amount': expense.amount, 'description': expense.description, 'assigned_to': expense.assigned_to}, can_assign=request.user.is_owner)
    if expense.recurring_id and 'assigned_to' in form.fields:
        form.fields['assigned_to'].help_text = 'Who is going to pay it. On a monthly expense this applies from this month on; earlier months keep theirs.'
    return render(request, 'components/form_page.html', {'form': form, 'title': f'Edit {expense.category} — {expense.villa.name if expense.villa_id else expense.business.name}', 'cancel_url': back})

def _villa_for_fixed_expenses(request, villa_pk):
    villa = get_object_or_404(selectors.villas_visible_to(request.user).select_related('business'), pk=villa_pk)
    if villa.is_sold:
        raise PermissionDenied('This villa has been sold. Fixed expenses cannot be configured.')
    if not (request.user.is_owner or selectors.is_business_manager_of(request.user, villa.business) or selectors.is_villa_staff_of(request.user, villa)):
        raise PermissionDenied('Only the Admin, Business Manager, or assigned Villa Staff can set fixed expenses.')
    return villa

@login_required
def recurring_create(request, villa_pk):
    villa = _villa_for_fixed_expenses(request, villa_pk)
    back = reverse('villas:villa_detail', args=[villa.pk]) + '#fixed-expenses'
    can_auto_debit = selectors.is_business_manager_of(request.user, villa.business)
    if request.method == 'POST':
        form = RecurringExpenseForm(request.POST, can_auto_debit=can_auto_debit, can_assign=request.user.is_owner)
        if form.is_valid():
            data = form.cleaned_data
            category = get_or_create_category(name=data['name'])
            if RecurringExpense.objects.filter(villa=villa, category=category).exists():
                form.add_error('name', f'{category.name} is already a fixed expense of this villa — edit it instead.')
            else:
                create_recurring_expense(villa=villa, category=category, amount=data['amount'], due_day=data['due_day'], auto_debit=data.get('auto_debit', False), assigned_to=data.get('assigned_to'), start_period=selected_month_start(request), created_by=request.user)
                messages.success(request, f'Fixed expense “{category.name}” added to {villa.name}.')
                return redirect(back)
    else:
        form = RecurringExpenseForm(can_auto_debit=can_auto_debit, can_assign=request.user.is_owner)
    names = expense_selectors.used_expense_names(selectors.expenses_visible_to(request.user))
    return render(request, 'components/form_page.html', {'form': form, 'title': f'Add fixed monthly expense — {villa.name}', 'cancel_url': back, 'expense_names': names, 'datalist_only': True})

@login_required
def recurring_edit(request, pk):
    recurring = get_object_or_404(RecurringExpense.objects.select_related('villa', 'villa__business', 'category'), pk=pk, villa__in=selectors.villas_visible_to(request.user))
    villa = _villa_for_fixed_expenses(request, recurring.villa_id)
    back = reverse('villas:villa_detail', args=[villa.pk]) + '#fixed-expenses'
    can_auto_debit = selectors.is_business_manager_of(request.user, villa.business)
    if request.method == 'POST':
        form = RecurringExpenseForm(request.POST, can_auto_debit=can_auto_debit, can_assign=request.user.is_owner)
        if form.is_valid():
            data = form.cleaned_data
            category = get_or_create_category(name=data['name'])
            clash = RecurringExpense.objects.filter(villa=villa, category=category).exclude(pk=recurring.pk).exists()
            if clash:
                form.add_error('name', f'{category.name} is already a fixed expense of this villa.')
            else:
                changes = {'category': category, 'amount': data['amount'], 'due_day': data['due_day']}
                if can_auto_debit:
                    changes['auto_debit'] = data.get('auto_debit', False)
                if data.get('assigned_to'):
                    changes['assigned_to'] = data['assigned_to']
                update_recurring_expense(recurring=recurring, updated_by=request.user, **changes)
                messages.success(request, f'“{category.name}” updated — it applies from this month; earlier months keep their amount.')
                return redirect(back)
    else:
        form = RecurringExpenseForm(can_auto_debit=can_auto_debit, can_assign=request.user.is_owner, initial={'name': recurring.category.name, 'amount': recurring.amount, 'due_day': recurring.due_day, 'auto_debit': recurring.auto_debit, 'assigned_to': recurring.assigned_to})
    names = expense_selectors.used_expense_names(selectors.expenses_visible_to(request.user))
    return render(request, 'components/form_page.html', {'form': form, 'title': f'Edit fixed expense — {recurring.category.name}', 'cancel_url': back, 'expense_names': names, 'datalist_only': True})

@login_required
def recurring_stop(request, pk):
    recurring = get_object_or_404(RecurringExpense.objects.select_related('villa', 'villa__business', 'category'), pk=pk, is_active=True, villa__in=selectors.villas_visible_to(request.user))
    villa = _villa_for_fixed_expenses(request, recurring.villa_id)
    back = reverse('villas:villa_detail', args=[villa.pk]) + '#fixed-expenses'
    if request.method == 'POST':
        form = ReasonForm(request.POST)
        if form.is_valid():
            deactivate_recurring_expense(recurring=recurring, updated_by=request.user, reason=form.cleaned_data['reason'])
            messages.success(request, f'“{recurring.category.name}” will no longer be generated each month.')
            return redirect(back)
    else:
        form = ReasonForm()
    return render(request, 'components/confirm_reason.html', {'form': form, 'title': f'Stop {recurring.category.name}?', 'message': 'No new monthly expense will be created. Expenses already generated stay on record.', 'cancel_url': back})


def _return_to(request, default):
    """After a popup action, back to the page it was opened from — with its filters and month — when that page is on this site."""
    return safe_next(request, request.POST.get('next') or request.GET.get('next'), default)

def _back_to(request, default):
    """Where to return after a one-tap action — only ever a path on this site."""
    from django.utils.http import url_has_allowed_host_and_scheme
    target = request.POST.get('next', '')
    return target if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}, require_https=request.is_secure()) else default

@login_required
@require_POST
def expense_batch(request, action='paid'):
    """Bulk mark paid or bulk verify selected expenses in one tap."""
    ids = request.POST.getlist('expense_ids')
    qs = selectors.expenses_visible_to(request.user).filter(pk__in=ids, status=Expense.Status.ACTIVE).select_related('villa', 'business', 'category', 'recurring')
    count = 0
    for exp in qs:
        try:
            if action == 'paid' and not exp.paid_on and can_pay_expense(request.user, exp):
                admin = request.user.is_owner or selectors.is_business_manager_of(request.user, exp.business)
                mark_expense_paid(expense=exp, paid_on=date.today(), payment_method=Expense.Method.BANK_TRANSFER if admin else Expense.Method.CASH, marked_by=request.user)
                count += 1
            elif action == 'verify' and exp.paid_on and not exp.verified_at:
                verify_expense(expense=exp, verified_by=request.user)
                count += 1
        except (DomainError, PermissionDenied):
            pass
    if count:
        messages.success(request, f'{count} expense(s) {"verified" if action == "verify" else "marked as paid"}.')
    return redirect(_back_to(request, reverse('expenses:list')))

@login_required
@require_POST
def expense_quick_paid(request, pk):
    """One tap: 'Paid'. Staff-paid money awaits the admin's verification; the admin's own payment is final."""
    expense = get_object_or_404(selectors.expenses_visible_to(request.user).select_related('villa', 'business', 'category', 'recurring'), pk=pk)
    if not can_pay_expense(request.user, expense):
        raise PermissionDenied('You cannot settle this expense.')
    is_admin = request.user.is_owner or selectors.is_business_manager_of(request.user, expense.business)
    try:
        mark_expense_paid(expense=expense, paid_on=date.today(), payment_method=Expense.Method.BANK_TRANSFER if is_admin else Expense.Method.CASH, marked_by=request.user)
    except DomainError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'{expense.category} marked paid.' if is_admin else f'{expense.category} marked paid — the admin will verify it.')
    return redirect(_back_to(request, reverse('expenses:list')))

@login_required
@require_POST
def expense_verify(request, pk):
    """One tap: the Admin / Business Manager confirms a staff-paid expense as received."""
    expense = get_object_or_404(selectors.expenses_visible_to(request.user).select_related('villa', 'business', 'category'), pk=pk)
    try:
        verify_expense(expense=expense, verified_by=request.user)
    except DomainError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f'{expense.category} verified.')
    return redirect(_back_to(request, reverse('expenses:list')))
