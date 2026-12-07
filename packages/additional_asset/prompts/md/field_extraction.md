
=== SERIAL NUMBER AND EMPLOYEE NAME (read only what is printed or written) ===
Two photos are provided: a close-up of the asset-tag sticker and a photo of the asset. Their order may vary.
Look at BOTH photos.

"serial_no": the manufacturer's serial number of the TAGGED asset (the object the asset-tag sticker is fixed on).
- Read it from a maker's label or metal nameplate on any side of that asset, in either photo, from that
  asset's own screen (for example a system information page), or from a handwritten note or sticker on that
  asset.
- It counts ONLY when the word next to it is S/N, SN, Serial No., Serial Number, Sr. No., Sl. No. or
  Service Tag.
- NEVER return the number on the company asset-tag sticker, even if that sticker says "Sr. No.". That is the
  tag number, not the serial number.
- Do NOT return a model number, part number (P/N), product number, IMEI, MAC address, or any number without
  a serial word next to it.
- Do NOT read the labels of other objects in the photo (a charger, a monitor standing on a tagged desk, a UPS
  nearby), of parts (battery, hard disk), or of boxes, invoices and warranty cards.
- Copy it exactly as printed or written, without spaces.
- If any character is unclear, or the number is cut off or covered, return null. Never guess.

"serial_source": "label" when serial_no was read from a printed label or nameplate, "screen" when it was read
from a screen, "handwritten" when it was written by hand, null when serial_no is null.

"user_names": the names of people printed on an employee ID card, access card or name badge in either photo,
wherever the card is (held, worn, or lying on a surface).
"handwritten_names": the names of people written by hand on a note or sticker on the asset, in either photo.
For both lists:
- Copy each name as printed or written, in English letters. Skip a name written only in another script.
- The person's name only: leave out the company name, job title, ID number and any other text.
- IGNORE every other name: printed "Allotted to" or "Issued to" labels, desk nameplates, and names on
  screens, papers or visiting cards.
- Write each different name once, at most 5 per list. Use [] when there is none.
