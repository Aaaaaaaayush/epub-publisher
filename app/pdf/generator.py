from __future__ import annotations
import io
from sqlalchemy.orm import Session
from app.models.document import Document, Section
from app.epub.generator import MarkdownToHtmlConverter
from app.utils.safe_media import PDF_BASE_URL, pdf_url_fetcher
import re

class PdfGenerator:
    """
    Independent compiler that consolidates database sections into a single HTML document,
    strips embedded answers to build a structured Answer Key appendix, checks for unsupported
    video media to output printable error banners, and compiles to PDF via WeasyPrint.
    """
    def __init__(self, db: Session):
        self.db = db
        self.converter = MarkdownToHtmlConverter()

    def generate(self, document_id: str, dest_file_obj, user=None) -> bool:
        doc_record = self.db.query(Document).filter(Document.id == document_id).first()
        if not doc_record:
            raise ValueError("Document not found")
            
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
        
        # Add Title Page
        title_page = f"""
        <div class="title-page" style="text-align: center; padding-top: 150px; page-break-after: always;">
            <h1 style="font-size: 32pt; margin-bottom: 20px; color: #0f172a;">{doc_record.title}</h1>
            <p style="font-size: 16pt; color: #475569;">Author: {doc_record.author or "Unknown"}</p>
        </div>
        """
        html_parts.append(title_page)
        
        # Add Section Contents
        for sec in sections:
            if not sec.title:
                continue
                
            html_content = sec.html_content or ""
            
            if html_content:
                # Extract answers if present: <!-- ANSWER: B -->
                answers = re.findall(r'<!-- ANSWER:\s*(.*?)\s*-->', html_content)
                if answers:
                    answers_by_section[sec.title] = answers
                
                # Check for Video tags / urls (Print Error banner in PDF HTML)
                video_error_html = ""
                if "<video" in html_content or re.search(r'\.(mp4|webm|mov|ogg)\b', html_content, re.IGNORECASE):
                    video_error_html = """
                    <div style="border: 2px solid #ef4444; background-color: #fef2f2; color: #ef4444; padding: 12px; margin: 15px 0; font-weight: bold; border-radius: 4px; font-size: 10pt;">
                        [ERROR: Static PDF document cannot display interactive video media]
                    </div>
                    """
                
                # Strip answer tags from content body
                html_body = re.sub(r'<!-- ANSWER:\s*(.*?)\s*-->', '', html_content)
                
                
                # Prepend video error if present
                if video_error_html:
                    html_body = video_error_html + html_body
            else:
                html_body = ""
            
            page_break_style = 'page-break-before: always;' if sec.level == 1 else ''
            
            # If the markdown content already starts with a heading, do not duplicate it
            has_heading = bool(html_content) and html_content.strip().startswith("<h")
                
            header_html = ""
            if not has_heading and sec.title:
                header_html = f'<h{sec.level} style="color: #0f172a;">{sec.title}</h{sec.level}>'
                
            section_html = f"""
            <div class="section-container" style="{page_break_style}">
                {header_html}
                {html_body}
            </div>
            """
            html_parts.append(section_html)
            
        # Add Answer Key Page at the end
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
            <div class="section-container" style="page-break-before: always;">
                <h1 style="color: #0f172a;">Answer Key</h1>
                {"".join(ans_parts)}
            </div>
            """
            html_parts.append(ans_page)
            
        # Add layout and typography CSS styles
        full_html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <style>
                @page {{
                    size: A4;
                    margin: 2cm;
                }}
                body {{
                    font-family: Helvetica, Arial, sans-serif;
                    color: #333333;
                    line-height: 1.6;
                    font-size: 11pt;
                }}
                h1, h2, h3, h4, h5 {{
                    font-family: Helvetica, Arial, sans-serif;
                    font-weight: bold;
                    margin-top: 1.5em;
                    margin-bottom: 0.5em;
                }}
                h1 {{ 
                    font-size: 26pt; 
                    margin-top: 0; 
                    color: #1e3a8a; 
                    border-bottom: 2px solid #3b82f6; 
                    padding-bottom: 8px; 
                    margin-bottom: 24px;
                }}
                h2 {{ 
                    font-size: 18pt; 
                    color: #0f172a; 
                    border-bottom: 1px solid #e2e8f0; 
                    padding-bottom: 4px; 
                }}
                h3 {{ font-size: 14pt; color: #2563eb; }}
                p {{ margin-top: 0; margin-bottom: 1em; text-align: justify; }}
                ul, ol {{ margin-top: 0; margin-bottom: 1em; padding-left: 20px; }}
                li {{ margin-bottom: 0.5em; }}
                table {{
                    width: 100% !important;
                    max-width: 100% !important;
                    table-layout: auto !important;
                    word-wrap: break-word;
                    overflow-wrap: break-word;
                    border-collapse: collapse;
                    margin-top: 1.5em;
                    margin-bottom: 1.5em;
                }}
                th, td {{
                    border: 1px solid #cbd5e1;
                    padding: 8px;
                    font-size: 11.5pt;
                    text-align: left;
                    word-wrap: break-word !important;
                    overflow-wrap: break-word !important;
                    word-break: break-word !important;
                    white-space: normal !important;
                    max-width: 100% !important;
                }}
                th {{
                    background-color: #f8fafc;
                    font-weight: bold;
                }}
                .callout {{
                    border-left: 4px solid #3b82f6;
                    background-color: #eff6ff;
                    padding: 12px;
                    margin-top: 1.5em;
                    margin-bottom: 1.5em;
                    border-radius: 4px;
                }}
                .row-blue {{ background-color: #dbeafe; }}
                .row-green {{ background-color: #dcfce7; }}
                .row-orange {{ background-color: #ffedd5; }}
                .row-purple {{ background-color: #f3e8ff; }}
                .row-red {{ background-color: #fee2e2; }}
                .row-alt-grey {{ background-color: #f3f4f6; }}
                .cell-blue {{ background-color: #dbeafe; }}
                .cell-green {{ background-color: #dcfce7; }}
                .cell-orange {{ background-color: #ffedd5; }}
                .cell-purple {{ background-color: #f3e8ff; }}
                .cell-red {{ background-color: #fee2e2; }}
                .tb-table-blue, .tb-table-green, .tb-table-orange, .tb-table-purple, .tb-table-red {{
                    width: 100%; border-collapse: collapse; margin-top: 1.5em; margin-bottom: 1.5em;
                }}
                .tb-table-blue th, .tb-table-green th, .tb-table-orange th, .tb-table-purple th, .tb-table-red th {{
                    color: #ffffff; padding: 10px; text-align: left; font-weight: bold; border: 1px solid rgba(0,0,0,0.1);
                }}
                .tb-table-blue td, .tb-table-green td, .tb-table-orange td, .tb-table-purple td, .tb-table-red td {{
                    padding: 8px; border: 1px solid #e2e8f0; color: #333;
                }}
                .tb-table-blue tr:nth-child(even) td, .tb-table-green tr:nth-child(even) td, .tb-table-orange tr:nth-child(even) td, .tb-table-purple tr:nth-child(even) td, .tb-table-red tr:nth-child(even) td {{
                    background-color: #f8fafc;
                }}
                .tb-table-blue th {{ background-color: #2563c7; }}
                .tb-table-green th {{ background-color: #1f9d77; }}
                .tb-table-orange th {{ background-color: #d97c1f; }}
                .tb-table-purple th {{ background-color: #6d53c7; }}
                .tb-table-red th {{ background-color: #c4302b; }}
                .tb-box {{
                    font-family: Helvetica, Arial, sans-serif;
                    padding: 12px 14px;
                    margin-top: 10px;
                    margin-bottom: 10px;
                }}
                .tb-box__label {{
                    display: inline-block;
                    font-size: 8pt;
                    font-weight: bold;
                    text-transform: uppercase;
                    letter-spacing: 0.05em;
                    color: #ffffff;
                    padding: 4px 8px;
                    margin-bottom: 8px;
                }}
                .definition-box {{ background-color: #F3F1FB; color: #3B2C82; }}
                .definition-box .tb-box__label {{ background-color: #6D53C7; }}
                .note-box {{ background-color: #EEF1F3; color: #33414D; }}
                .note-box .tb-box__label {{ background-color: #5B6B7A; }}
                .example-box {{ background-color: #E9F6F1; color: #0F5C46; }}
                .example-box .tb-box__label {{ background-color: #1F9D77; }}
                .activity-box {{ background-color: #FFF3E7; color: #8A4C0C; }}
                .activity-box .tb-box__label {{ background-color: #D97C1F; }}
                .important-box {{ background-color: #FDECEC; color: #7E1E1B; }}
                .important-box .tb-box__label {{ background-color: #C4302B; }}
                .warning-box {{ background-color: #FFF8E1; color: #7A5A06; }}
                .warning-box .tb-box__label {{ background-color: #B8860B; }}
                .fact-box {{ background-color: #E8F6FA; color: #0A5D73; }}
                .fact-box .tb-box__label {{ background-color: #1090B0; }}
                .case-box {{ background-color: #F2F0EC; color: #4A4136; }}
                .case-box .tb-box__label {{ background-color: #74695A; }}
                .summary-box {{ background-color: #EDF6E9; color: #2E5E1F; }}
                .summary-box .tb-box__label {{ background-color: #4E9A34; }}
                .learning-box {{ background-color: #EEF0FC; color: #2C3585; }}
                .learning-box .tb-box__label {{ background-color: #4C5BC9; }}
                .exam-tip {{ background-color: #F7EEF9; color: #6A2678; }}
                .exam-tip .tb-box__label {{ background-color: #9A3FAE; }}
                .realworld-box {{ background-color: #E7F0FB; color: #163E7E; }}
                .realworld-box .tb-box__label {{ background-color: #2563C7; }}
                .formula-box {{ background-color: #F5F5F3; color: #232320; text-align: center; border: 1px solid #DEDCD4; padding: 12px; margin: 10px 0; }}
                .formula-box .tb-box__label {{ background-color: #40403A; color: #fff; padding: 4px 8px; font-size: 8pt; font-weight: bold; display: inline-block; margin-bottom: 8px; }}
                .flow-box {{ background-color: #FAFAF8; color: #232320; padding: 12px; border: 1px solid #E2E0D7; margin: 10px 0; }}
                .flow-box .tb-box__label {{ background-color: #6B6A61; color: #fff; padding: 4px 8px; font-size: 8pt; font-weight: bold; display: inline-block; margin-bottom: 8px; }}
                .timeline-box {{ background-color: #EEF5F3; color: #2B4E4B; padding: 12px; border: 1px solid #CDE2DB; margin: 10px 0; }}
                .timeline-box .tb-box__label {{ background-color: #4F7A78; color: #fff; padding: 4px 8px; font-size: 8pt; font-weight: bold; display: inline-block; margin-bottom: 8px; }}
                .key-term-block {{ background-color: #FCEAF1; color: #7A2951; padding: 12px; border-left: 4px solid #C2427A; margin: 10px 0; }}
                .key-term-block__term {{ font-weight: bold; background-color: #ffffff; border: 1px solid #F0B9D2; padding: 2px 6px; margin-right: 8px; border-radius: 4px; display: inline-block; }}
                .key-term-block__def {{ font-size: 11pt; color: #232320; }}
                .badge-icon {{ display: none !important; }}
                .tb-box__icon {{ display: none !important; }}
            </style>
        </head>
        <body>
            {"".join(html_parts)}
        </body>
        </html>
        """
        # Convert HTML to PDF using WeasyPrint
        try:
            from weasyprint import HTML  # needs system libraries; only PDF export depends on it
            HTML(string=full_html, base_url=PDF_BASE_URL, url_fetcher=pdf_url_fetcher).write_pdf(dest_file_obj)
            return True
        except Exception as e:
            print(f"PDF generation error: {e}")
            return False
