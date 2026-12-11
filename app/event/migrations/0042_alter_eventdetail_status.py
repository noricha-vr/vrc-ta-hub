from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('event', '0041_recordingeditorder_reopen_review'),
    ]

    operations = [
        migrations.AlterField(
            model_name='eventdetail',
            name='status',
            field=models.CharField(choices=[('draft', '下書き（公開前）'), ('pending', '承認待ち'), ('approved', '承認済み'), ('rejected', '却下')], db_index=True, default='approved', max_length=10, verbose_name='申請状態'),
        ),
    ]
