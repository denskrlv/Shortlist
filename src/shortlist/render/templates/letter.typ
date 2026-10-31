// Cover letter. All content arrives as JSON in sys.inputs.data and is inserted
// as plain strings, so text from the generator is never parsed as Typst markup.
#let d = json(bytes(sys.inputs.data))

#set document(title: d.subject, author: d.name)
#set page(paper: d.paper, margin: (x: 2.3cm, y: 2.2cm))
#set text(font: d.font, size: 11pt, lang: "en")
#set par(justify: false, leading: 0.68em, spacing: 1.15em)

#text(size: 20pt)[#d.name]
#v(-0.4em)
#text(size: 9.5pt)[#d.contact.join("  |  ")]
#v(1.6em)

#d.date
#v(0.8em)
#for line in d.recipient [#line \ ]
#v(0.8em)
#strong(d.subject)
#v(0.4em)

#d.greeting

#for p in d.paragraphs [
  #p

]
#d.closing \
#d.name
