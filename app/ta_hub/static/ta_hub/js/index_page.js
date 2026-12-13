document.addEventListener('DOMContentLoaded', function () {
    const timetableLink = document.querySelector('a[href="#vket-timetable"]');
    if (timetableLink) {
        timetableLink.addEventListener('click', function (event) {
            const timetable = document.getElementById('vket-timetable');
            if (timetable) {
                event.preventDefault();
                timetable.scrollIntoView({ behavior: 'smooth', block: 'start' });
            }
        });
    }

    // Googleカレンダー連携UIの折りたたみ状態に応じてトグルテキストを切り替え
    const calendarCollapse = document.getElementById('calendarSyncDetails');
    if (calendarCollapse) {
        const toggleIcon = calendarCollapse.closest('.card').querySelector('.calendar-toggle-icon');
        if (toggleIcon) {
            const toggleOpen = toggleIcon.querySelector('.toggle-open');
            const toggleClose = toggleIcon.querySelector('.toggle-close');

            calendarCollapse.addEventListener('show.bs.collapse', function () {
                toggleOpen.classList.add('d-none');
                toggleClose.classList.remove('d-none');
            });

            calendarCollapse.addEventListener('hide.bs.collapse', function () {
                toggleOpen.classList.remove('d-none');
                toggleClose.classList.add('d-none');
            });
        }
    }
});
