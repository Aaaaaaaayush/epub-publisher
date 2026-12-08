from __future__ import annotations
import re
import base64
import mimetypes
from pathlib import Path
from bs4 import BeautifulSoup
from docx import Document as PyDocxDocument
from docx.opc.part import Part
from docx.oxml.shared import OxmlElement
from docx.oxml.ns import qn
from sqlalchemy.orm import Session
from app.models.document import Document, Section
from app.utils.safe_media import upload_path
from app.config.settings import settings

class DocxGenerator:
    def __init__(self, db: Session):
        self.db = db

    def generate(self, document_id: str, user=None) -> PyDocxDocument:
        doc_record = self.db.query(Document).filter(Document.id == document_id).first()
        if not doc_record:
            raise ValueError("Document not found")
            
        doc = PyDocxDocument()
        
        # Get all sections ordered by position
        sections = self.db.query(Section)\
            .filter(Section.document_id == document_id)\
            .order_by(Section.position)\
            .all()
            
        if user:
            def is_section_readable(u, d, s, db_session) -> bool:
                if u.is_admin or d.owner_id == u.id:
                    return True
                if not d.is_collaborative:
                    return d.owner_id == u.id
                from app.models.document import BookAccess, UserPermission
                has_access = db_session.query(BookAccess).filter(BookAccess.document_id == d.id, BookAccess.user_id == u.id).first() is not None
                if not has_access:
                    return False
                frontmatter_titles = ["Title Page", "Copyright", "About the Book", "About the Author", "Key Features", "Acknowledgement", "Course Outcomes", "Syllabus"]
                curr = s
                visited = set()
                while curr and curr.parent_id and curr.id not in visited:
                    visited.add(curr.id)
                    curr = db_session.query(Section).filter(Section.id == curr.parent_id).first()
                if not curr:
                    return False
                if curr.title in frontmatter_titles:
                    return True
                perm = db_session.query(UserPermission).filter(
                    (UserPermission.document_id == d.id) &
                    (UserPermission.section_id == curr.id) &
                    ((UserPermission.user_id == u.id) | (UserPermission.user_id == -1))
                ).first()
                return perm is not None
            sections = [sec for sec in sections if is_section_readable(user, doc_record, sec, self.db)]
            
        html_parts = []
        answers_by_section = {}
        
        # Title Page
        title_page = f"""
        <div style="text-align: center; padding-top: 50px;">
            <h1 style="font-size: 32pt; margin-bottom: 20px; color: #0f172a;">{doc_record.title}</h1>
            <p style="font-size: 16pt; color: #475569;">Author: {doc_record.author or "Unknown"}</p>
        </div>
        <br clear="all" style="page-break-before:always" />
        """
        html_parts.append(title_page)
        
        box_map = {
            'definition-box': ('#F3F1FB', '#6d53c7', 'D', 'DEFINITION'),
            'note-box': ('#EEF1F3', '#4a5568', 'i', 'NOTE'),
            'example-box': ('#E9F6F1', '#1f9d77', 'E', 'EXAMPLE'),
            'activity-box': ('#FFF3E7', '#d97c1f', 'A', 'ACTIVITY'),
            'important-box': ('#FDECEC', '#c4302b', '!', 'IMPORTANT'),
            'warning-box': ('#FFF8E1', '#f59e0b', '⚠', 'WARNING'),
            'fact-box': ('#E8F6FA', '#06b6d4', '?', 'DID YOU KNOW'),
            'case-box': ('#F2F0EC', '#78716c', 'C', 'CASE STUDY'),
            'summary-box': ('#EDF6E9', '#65a30d', 'S', 'SUMMARY'),
            'learning-box': ('#EEF0FC', '#4f46e5', 'L', 'LEARNING OBJECTIVES'),
            'exam-tip': ('#F7EEF9', '#d946ef', '✓', 'EXAM TIP'),
            'realworld-box': ('#E7F0FB', '#2563eb', 'R', 'REAL WORLD'),
            'checkpoint-box': ('#E5EDF4', '#0ea5e9', '✓', 'CHECKPOINT'),
            'myth-box': ('#FBEDEE', '#e11d48', '!', 'MYTH BUSTER'),
            'key-term-block': ('#FCEAF1', '#C2427A', 'K', 'KEY TERM'),
            'formula-box': ('#F5F5F3', '#40403A', 'ƒ', 'FORMULA'),
            'flow-box': ('#FAFAF8', '#6B6A61', '→', 'FLOW DIAGRAM'),
            'timeline-box': ('#EEF5F3', '#4F7A78', 'T', 'TIMELINE')
        }
        
        for sec in sections:
            if not sec.title:
                continue
                
            html_content = sec.html_content or ""
            
            if html_content:
                # Extract answers
                answers = re.findall(r'<!-- ANSWER:\s*(.*?)\s*-->', html_content)
                if answers:
                    answers_by_section[sec.title] = answers
                
                # Strip answer tags
                html_body = re.sub(r'<!-- ANSWER:\s*(.*?)\s*-->', '', html_content)
                
                soup = BeautifulSoup(html_body, 'html.parser')
                
                # Convert images to base64
                for img in soup.find_all('img'):
                    src = img.get('src', '')
                    if src.startswith(('uploads/', '/uploads/')):
                        filepath = upload_path(src)
                        if filepath:
                            mime_type, _ = mimetypes.guess_type(filepath)
                            mime_type = mime_type or 'image/png'
                            try:
                                with open(filepath, 'rb') as f:
                                    b64_str = base64.b64encode(f.read()).decode('utf-8')
                                img['src'] = f"data:{mime_type};base64,{b64_str}"
                            except Exception:
                                img.decompose()
                        else:
                            img.decompose()
                    elif src.startswith('blob:'):
                        img.decompose()
                        
                # Convert divs to tables for Microsoft Word compatibility
                for box_class, (bg_color, border_color, icon_text, title_text) in box_map.items():
                    for div in soup.find_all('div', class_=box_class):
                        table = soup.new_tag('table', style=f"width: 100%; border-collapse: collapse; margin: 15px 0; border-left: 4px solid {border_color}; background-color: {bg_color}; border-top: 1px solid #e5e7eb; border-right: 1px solid #e5e7eb; border-bottom: 1px solid #e5e7eb;")
                        tr = soup.new_tag('tr')
                        td = soup.new_tag('td', style="padding: 15px;")
                        
                        # Apply label styling
                        label_div = div.find('div', class_='tb-box__label')
                        if label_div:
                            label_p = soup.new_tag('p', style=f"margin-top: 0; margin-bottom: 10px; font-weight: bold; color: {border_color}; font-size: 11pt; text-transform: uppercase;")
                            icon_span_styled = soup.new_tag('span', style=f"font-weight: bold; font-size: 14pt; font-family: 'Segoe UI Symbol', sans-serif;")
                            icon_span_styled.string = icon_text + "  "
                            label_p.append(icon_span_styled)
                            title_span = soup.new_tag('span')
                            title_span.string = title_text
                            label_p.append(title_span)
                            label_div.replace_with(label_p)
                        else:
                            label_p = soup.new_tag('p', style=f"margin-top: 0; margin-bottom: 10px; font-weight: bold; color: {border_color}; font-size: 11pt; text-transform: uppercase;")
                            icon_span_styled = soup.new_tag('span', style=f"font-weight: bold; font-size: 14pt; font-family: 'Segoe UI Symbol', sans-serif;")
                            icon_span_styled.string = icon_text + "  "
                            label_p.append(icon_span_styled)
                            title_span = soup.new_tag('span')
                            title_span.string = title_text
                            label_p.append(title_span)
                            td.append(label_p)

                        # Fix formula/flow specific components for Word
                        for expr in div.find_all('div', class_='formula-box__expr'):
                            expr.name = 'p'
                            expr['style'] = "font-family: 'Courier New', Courier, monospace; font-size: 14pt; text-align: center; margin: 15px 0;"
                        for note in div.find_all('div', class_='formula-box__note'):
                            note.name = 'p'
                            note['style'] = "font-size: 10pt; color: #666; text-align: center; margin-top: 5px;"
                            
                        # Fix key-term-block terms spacing and styling for Word
                        for term in div.find_all('span', class_='key-term-block__term'):
                            term['style'] = "font-weight: bold; color: #7A2951; background-color: #ffffff; border: 1px solid #F0B9D2; padding: 2px 5px;"
                            term.string = (term.get_text() or "") + "  "
                            
                        for child in list(div.children):
                            td.append(child)
                        tr.append(td)
                        table.append(tr)
                        div.replace_with(table)
                        
                # Ensure all tables have borders for Microsoft Word
                for table in soup.find_all('table'):
                    if 'tb-table' in ' '.join(table.get('class', [])) or not table.get('style'):
                        table['border'] = '1'
                        table['cellpadding'] = '8'
                        table['cellspacing'] = '0'
                        style = table.get('style', '')
                        table['style'] = style + "; border-collapse: collapse; border: 1px solid #cbd5e1;"
                        
                html_body = str(soup)
            else:
                html_body = ""
                
            has_heading = html_body.strip().startswith("<h") if html_body else False
            header_html = ""
            if not has_heading and sec.title:
                header_html = f'<h{min(sec.level, 5)} style="color: #0f172a;">{sec.title}</h{min(sec.level, 5)}>'
                
            page_break = '<br clear="all" style="page-break-before:always" />' if sec.level == 1 else ''
            
            section_html = f"""
            <div>
                {page_break}
                {header_html}
                {html_body}
            </div>
            """
            html_parts.append(section_html)
            
        if answers_by_section:
            ans_parts = []
            for sec_title, ans_list in answers_by_section.items():
                list_items = "".join(f"<li>Q{i}. {ans}</li>" for i, ans in enumerate(ans_list, 1))
                ans_parts.append(f"""
                <h2 style="font-size: 14pt; margin-top: 1.5em; color: #1e293b;">{sec_title}</h2>
                <ul style="list-style-type: none; padding-left: 0;">
                    {list_items}
                </ul>
                """)
                
            ans_page = f"""
            <div>
                <br clear="all" style="page-break-before:always" />
                <h1 style="color: #0f172a;">Answer Key</h1>
                {"".join(ans_parts)}
            </div>
            """
            html_parts.append(ans_page)
            
        # Add CSS
        full_html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <style>
                body {{ font-family: 'Segoe UI', Arial, sans-serif; font-size: 11pt; line-height: 1.6; color: #334155; }}
                h1, h2, h3, h4, h5 {{ color: #0f172a; margin-top: 1.5em; margin-bottom: 0.5em; }}
                h1 {{ font-size: 24pt; border-bottom: 2px solid #e2e8f0; padding-bottom: 8px; }}
                h2 {{ font-size: 18pt; }}
                h3 {{ font-size: 14pt; }}
                p {{ margin-bottom: 1em; }}
                img {{ max-width: 100%; height: auto; }}
                
                table {{ border-collapse: collapse; width: 100%; margin-bottom: 1.5em; border: 1px solid #cbd5e1; }}
                th, td {{ border: 1px solid #cbd5e1; padding: 10px; text-align: left; }}
                th {{ background-color: #f1f5f9; font-weight: bold; }}
                
                .tb-table-blue th {{ background-color: #2563eb !important; color: white !important; }}
                .tb-table-green th {{ background-color: #16a34a !important; color: white !important; }}
                .tb-table-orange th {{ background-color: #ea580c !important; color: white !important; }}
                .tb-table-purple th {{ background-color: #9333ea !important; color: white !important; }}
                .tb-table-red th {{ background-color: #dc2626 !important; color: white !important; }}
                
                .row-blue td {{ background-color: #dbeafe !important; }}
                .row-green td {{ background-color: #dcfce7 !important; }}
                .row-orange td {{ background-color: #ffedd5 !important; }}
                .row-purple td {{ background-color: #f3e8ff !important; }}
                .row-red td {{ background-color: #fee2e2 !important; }}
                .row-alt-grey td {{ background-color: #f3f4f6 !important; }}
                
                .cell-blue {{ background-color: #dbeafe !important; }}
                .cell-green {{ background-color: #dcfce7 !important; }}
                .cell-orange {{ background-color: #ffedd5 !important; }}
                .cell-purple {{ background-color: #f3e8ff !important; }}
                .cell-red {{ background-color: #fee2e2 !important; }}
                
                .box-header {{ font-weight: bold; margin-bottom: 5px; }}
                .key-term {{ font-weight: bold; color: #4f46e5; text-decoration: underline; text-decoration-color: #e0e7ff; text-decoration-thickness: 2px; text-underline-offset: 3px; }}
            </style>
        </head>
        <body>
            {"".join(html_parts)}
        </body>
        </html>
        """
        
        # Add HTML using altChunk
        package = doc.part.package
        partname = package.next_partname('/word/embeddings/chunk%d.html')
        altchunk_part = Part(
            partname, 
            'text/html', 
            full_html.encode('utf-8'), 
            package
        )
        rId = doc.part.relate_to(altchunk_part, 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/aFChunk')
        
        altChunk = OxmlElement('w:altChunk')
        altChunk.set(qn('r:id'), rId)
        doc.element.body.append(altChunk)
        
        return doc
