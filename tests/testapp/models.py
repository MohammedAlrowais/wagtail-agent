from django.db import models
from modelcluster.contrib.taggit import ClusterTaggableManager
from modelcluster.fields import ParentalKey
from taggit.models import TaggedItemBase
from wagtail import blocks
from wagtail.admin.panels import FieldPanel
from wagtail.admin.panels import InlinePanel
from wagtail.fields import RichTextField
from wagtail.fields import StreamField
from wagtail.images.blocks import ImageChooserBlock
from wagtail.models import DraftStateMixin
from wagtail.models import LockableMixin
from wagtail.models import Orderable
from wagtail.models import Page
from wagtail.models import PreviewableMixin
from wagtail.models import RevisionMixin
from wagtail.search import index
from wagtail.snippets.models import register_snippet


class HomePage(Page):
    subpage_types = ["testapp.NewsIndexPage"]


class NewsIndexPage(Page):
    parent_page_types = ["testapp.HomePage"]
    subpage_types = ["testapp.NewsPage"]


class CardBlock(blocks.StructBlock):
    heading = blocks.CharBlock(max_length=40)
    text = blocks.RichTextBlock(features=["bold", "link"])
    image = ImageChooserBlock(required=False)


class NewsPage(Page):
    date = models.DateField("news date")
    intro = models.CharField(max_length=120, help_text="One sentence shown in lists.")
    body = RichTextField(blank=True, features=["h2", "bold", "italic", "link", "ol", "ul"])
    category = models.ForeignKey("testapp.Category", null=True, blank=True, on_delete=models.SET_NULL)
    content = StreamField(
        [
            ("heading", blocks.CharBlock()),
            ("paragraph", blocks.RichTextBlock()),
            ("card", CardBlock()),
            ("bullets", blocks.ListBlock(blocks.CharBlock())),
        ],
        blank=True,
    )

    tags = ClusterTaggableManager(through="testapp.NewsPageTag", blank=True)

    parent_page_types = ["testapp.NewsIndexPage"]
    subpage_types = []

    content_panels = [
        *Page.content_panels,
        FieldPanel("date"),
        FieldPanel("intro"),
        FieldPanel("category"),
        FieldPanel("body"),
        FieldPanel("content"),
        FieldPanel("tags"),
        InlinePanel("faqs", label="FAQs"),
    ]
    search_fields = [*Page.search_fields, index.SearchField("intro"), index.SearchField("body")]


class NewsPageTag(TaggedItemBase):
    content_object = ParentalKey(NewsPage, related_name="tagged_items", on_delete=models.CASCADE)


class NewsFaq(Orderable):
    page = ParentalKey(NewsPage, related_name="faqs", on_delete=models.CASCADE)
    question = models.CharField(max_length=255)
    answer = models.TextField()


@register_snippet
class Category(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField()

    def __str__(self):
        return self.name


@register_snippet
class Person(DraftStateMixin, LockableMixin, RevisionMixin, PreviewableMixin, models.Model):
    name = models.CharField(max_length=100)
    role = models.CharField(max_length=100, blank=True)
    bio = RichTextField(blank=True, features=["bold", "italic", "link"])
    photo = models.ForeignKey("wagtailimages.Image", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    def __str__(self):
        return self.name

    def get_preview_template(self, request, mode_name):
        return "testapp/person.html"
