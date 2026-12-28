"""The one design of Travelian's customer documents (quotations and invoices): one template, one stylesheet, one renderer.

A document is described as data (model.Document) and printed by render.html / render.pdf / render.pages_png. The PNG is the
PDF rasterised and the on-screen page is the same HTML, so they always match. Never write another template for a document.
"""
