from django.views.generic import TemplateView


class APIGuideView(TemplateView):
    template_name = 'api_v1/guide.html'
