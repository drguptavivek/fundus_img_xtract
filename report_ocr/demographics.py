"""Read explicit report age/sex labels; never infer or invent demographics."""
from __future__ import annotations

from dataclasses import dataclass
import re

MIN_CONFIDENCE = 85
AGE = re.compile(r'\bage\s*[:\-]?\s*(\d{1,3})(?!\d)\b', re.I)
SEX = re.compile(r'\b(?:gender|sex)\s*[:\-]?\s*(female|male|other|f|m)\b', re.I)


@dataclass(frozen=True)
class Demographics:
    age: int | None = None
    sex: str | None = None

    def to_dict(self):
        return {key: value for key, value in (('patient_age_yrs', self.age), ('sex', self.sex)) if value is not None}


def parse_ocr_data(data: dict) -> Demographics:
    """Require a unique, clearly labelled value and confident label/value tokens."""
    words=[]
    indices=list(range(len(data.get('text', []))))
    if all(len(data.get(key, []))==len(indices) for key in ('left','top','height')):
        # Sparse OCR modes may emit a right-hand value before its left-hand label.
        # Reconstruct visual rows before parsing explicit Age/Gender labels.
        lines=[]
        for i in sorted(indices,key=lambda i:(data['top'][i],data['left'][i])):
            if not data['text'][i].strip():
                continue
            center=data['top'][i]+data['height'][i]/2
            line=next((row for row in lines if abs(row[0]-center)<=max(8,min(row[1],data['height'][i])*.6)),None)
            if line is None:
                lines.append([center,data['height'][i],[i]])
            else:
                line[2].append(i)
        indices=[i for row in sorted(lines,key=lambda row:row[0]) for i in sorted(row[2],key=lambda i:data['left'][i])]
    for i in indices:
        word=data['text'][i]
        if word.strip():
            try:
                confidence=float(data['conf'][i])
            except (IndexError, KeyError, ValueError, TypeError):
                confidence=-1
            words.append((word.strip(), confidence))
    text=''
    spans=[]
    for word, confidence in words:
        start=len(text)
        text+=word+' '
        spans.append((start,len(text)-1,confidence))
    def values(pattern, normalize):
        found=[]
        for match in pattern.finditer(text):
            confident=all(conf >= MIN_CONFIDENCE for start,end,conf in spans if start < match.end() and end > match.start())
            value=normalize(match.group(1))
            if pattern is AGE and re.match(r'\s*(?:[./]\d|months?\b|mths?\b|weeks?\b|days?\b)', text[match.end():], re.I):
                value=None
            # An uncertain duplicate label is also a reason to leave this field empty.
            found.append(value if confident else None)
        return found[0] if found and None not in found and len(set(found))==1 else None
    age=values(AGE,lambda value: int(value) if 0 <= int(value) <= 120 else None)
    sex=values(SEX,lambda value: {'m':'male','f':'female'}.get(value.lower(),value.lower()))
    return Demographics(age,sex)


def extract_from_image(image) -> Demographics:
    import pytesseract
    # Sampled legacy A4 pages at 300 dpi: DR labels near y=460; glaucoma
    # age near y=783 and gender near y=906 (2480x3509). This band covers both.
    header=image.crop((int(image.width*.36),int(image.height*.10),int(image.width*.94),int(image.height*.31)))
    readings=[]
    for mode in (6,11):
        data=pytesseract.image_to_data(header,config=f'--psm {mode}',output_type=pytesseract.Output.DICT,timeout=30)
        readings.append(parse_ocr_data(data))
    # Two layout modes must independently agree. For a field lost in the broader
    # header layout, retry just the sampled DR/glaucoma label/value positions.
    agreed = {}
    boxes = {
        'age': ((.69,.11,.88,.16),(.65,.20,.90,.25)),
        'sex': ((.38,.11,.60,.16),(.40,.24,.65,.29)),
    }
    for field in ('age','sex'):
        first,second = (getattr(value,field) for value in readings)
        if first is not None and first==second:
            agreed[field]=first
            continue
        candidates=[]
        for left,top,right,bottom in boxes[field]:
            crop=image.crop((int(image.width*left),int(image.height*top),int(image.width*right),int(image.height*bottom)))
            values=[]
            for mode in (6,11):
                data=pytesseract.image_to_data(crop,config=f'--psm {mode}',output_type=pytesseract.Output.DICT,timeout=30)
                values.append(getattr(parse_ocr_data(data),field))
            if values[0] is not None and values[0]==values[1]:
                candidates.append(values[0])
        if candidates and len(set(candidates))==1:
            agreed[field]=candidates[0]
    if 'age' not in agreed:
        from PIL import Image, ImageOps
        # Sparse page segmentation misreads a few otherwise clear digit pairs.
        # Isolate the labelled age line, excluding the rule/date line, then
        # require two appropriate line layouts to agree at the same confidence.
        candidates=[]
        for left,top,right,bottom in ((.69,.125,.88,.145),(.65,.214,.90,.238)):
            line=image.crop((int(image.width*left),int(image.height*top),int(image.width*right),int(image.height*bottom)))
            enlarged=ImageOps.autocontrast(line.convert('L')).resize((line.width*3,line.height*3),Image.Resampling.LANCZOS)
            for variant in (line,enlarged):
                values=[]
                for mode in (6,7):
                    data=pytesseract.image_to_data(variant,config=f'--psm {mode}',output_type=pytesseract.Output.DICT,timeout=30)
                    values.append(parse_ocr_data(data).age)
                if values[0] is not None and values[0]==values[1]:
                    candidates.append(values[0])
                    break
        if candidates and len(set(candidates))==1:
            agreed['age']=candidates[0]
    return Demographics(**agreed)


def combine_readings(readings) -> Demographics:
    """Retain clear fields, omitting disagreements among pages actually read."""
    values = {}
    for field in ('age', 'sex'):
        candidates = {getattr(reading, field) for reading in readings if getattr(reading, field) is not None}
        values[field] = next(iter(candidates)) if len(candidates) == 1 else None
    return Demographics(**values)


def extract_pdf(source, *, required_fields=('patient_age_yrs', 'sex')) -> Demographics:
    """Stop at sufficient clear fields; try a later page if needed, without guessing."""
    import fitz
    from PIL import Image
    with (fitz.open(stream=source,filetype='pdf') if isinstance(source,bytes) else fitz.open(source)) as doc:
        if not len(doc):
            return Demographics()
        readings=[]
        for page in doc:
            pix=page.get_pixmap(dpi=300)
            image=Image.frombytes('RGB', [pix.width,pix.height],pix.samples)
            readings.append(extract_from_image(image))
            combined=combine_readings(readings)
            if all(field in combined.to_dict() for field in required_fields):
                return combined
        return combine_readings(readings)


def fill_missing(encounter, demographics: Demographics) -> tuple[str, ...]:
    """Use the same metadata conventions and lookups as the DR/DME client."""
    from remote_inference.dr_dme_service import _patient_value
    metadata=dict(encounter.metadata_json or {})
    filled=[]
    if demographics.age is not None and _patient_value(encounter,'age','patient_age_yrs','age','patient_age','age_yrs') in (None,''):
        metadata['patient_age_yrs']=demographics.age
        filled.append('patient_age_yrs')
    if demographics.sex is not None and _patient_value(encounter,'sex','sex','gender') in (None,''):
        metadata['sex']=demographics.sex
        filled.append('sex')
    if filled:
        encounter.metadata_json=metadata
    return tuple(filled)
