import unittest

from tools.browser_apply import classify_field, normalize_label

TEXT_LABELS = [
 ("What is your current company?", "current_company"),
 ("Please provide the name of your current (or most recent) company", "current_company"),
 ("Work Experience: Current/Previous Employer", "current_company"),
 ("Who is your current employer?", "current_company"),
 ("Most recent employer", "current_company"),
 ("Company you currently work for", "current_company"),
 ("Current organization", "current_company"),
 ("Empresa actual", "current_company"),
 ("Empresa actual *", "current_company"),
 ("Where do you currently work?", "current_company"),
 ("What is your current job title?", "current_title"),
 ("Current/most recent role", "current_title"),
 ("What is your Preferred Last Name?", "last_name"),
 ("Preferred Last name off", "last_name"),
 ("Last Name (required)", "last_name"),
 ("Apellido", "last_name"),
 ("Apellidos *", "last_name"),
 ("Sobrenome", "last_name"),
 ("Nachname", "last_name"),
 ("Nom de famille", "last_name"),
 ("Family name", "last_name"),
 ("First Name", "first_name"),
 ("Nombre", "first_name"),
 ("Primer nombre", "first_name"),
 ("Vorname", "first_name"),
 ("Prénom", "first_name"),
 ("Primeiro nome", "first_name"),
 ("What's the name you'd prefer us to use throughout the interview process?", "first_name"),
 ("Preferred first name", "first_name"),
 ("What should we call you?", "first_name"),
 ("Full name", "full_name"),
 ("Nombre completo", "full_name"),
 ("Nome completo", "full_name"),
 ("Nombre y apellido", "full_name"),
 ("Legal name", "full_name"),
 ("Your name", "full_name"),
 ("Email address", "email"),
 ("Correo electrónico", "email"),
 ("Contact e-mail *", "email"),
 ("Teléfono", "phone"),
 ("Telefone", "phone"),
 ("Mobile number", "phone"),
 ("Phone number (with country code)", "phone"),
 ("WhatsApp number", "phone"),
 ("LinkedIn Profile (Due to an industry-wide increase in fraudulent applications, we ask candidates to provide the URL of their LinkedIn)", "linkedin"),
 ("LinkedIn URL", "linkedin"),
 ("Link to your LinkedIn profile", "linkedin"),
 ("GitHub URL", "github"),
 ("Please share links to your GitHub profile or public code repositories, if available", "github"),
 ("Portfolio or personal website", "portfolio"),
 ("Other website urls[Other]", "portfolio"),
 ("Website", "portfolio"),
 ("Where would you be located?", "location"),
 ("Where are you currently based?", "location"),
 ("Where will you be working from?", "location"),
 ("Current location", "location"),
 ("City", "location"),
 ("Ciudad", "location"),
 ("Cidade", "location"),
 ("Location (City, Country)", "location"),
 ("What was your area of study? field-65 off", "discipline"),
 ("At which university did you earn your degree? field-69 off", "school"),
 ("Which university did you attend?", "school"),
 ("School", "school"),
 ("University / College", "school"),
 ("Degree", "degree"),
 ("Highest level of education", None),
 ("Field of study", "discipline"),
 ("Major", "discipline"),
 ("Graduation year", "end_year"),
 ("When did you graduate?", "end_year"),
 ("Are you authorized to work in the United States?", None),
 ("Will you require visa sponsorship?", None),
 ("Salary expectations", None),
 ("Notice period CA_4224", None),
 ("Which university friend referred you?", None),
 ("Gender", None),
 ("Country", "country"),
 ("Nationality", "citizenship"),
 ("Nombre de la empresa", None),
 ("Nombre del puesto", None),
 ("Can we contact you by email?", None),
 ("Do you have a mobile phone?", None),
 ("Are you comfortable working in a hybrid setup?", None),
 ("What is your phone number?", "phone"),
 ("What is your email address?", "email"),
 ("Please provide your best email address", "email"),
 ("What is your current position?", "current_title"),
 ("What is your latest employer?", "current_company"),
 ("Describe your last role in detail", None),
 ("Why do you want to work at our company?", None),
 ("City, State, Country", "location"),
 ("Country of residence", "country"),
 ("Previous company", None),
 ("Company name", "current_company"),
]
FILE_LABELS = [("Resume/CV", "resume_file"), ("Attach your CV", "resume_file"), ("Cover letter", "cover_letter_file"), ("Curriculum vitae *", "resume_file"), ("Carta de presentación (Optional)", "cover_letter_file"), ("Lebenslauf", "resume_file")]


class FieldLabelTests(unittest.TestCase):
    def test_text_labels_map_to_profile_keys(self):
        for label, expected in TEXT_LABELS:
            with self.subTest(label=label):
                self.assertEqual(classify_field(label), expected)

    def test_file_labels_map_to_documents(self):
        for label, expected in FILE_LABELS:
            with self.subTest(label=label):
                self.assertEqual(classify_field(label, "input", "file"), expected)

    def test_normalize_label_drops_accents_and_form_noise(self):
        self.assertEqual(normalize_label("Teléfono * (Optional) field-12 CA_4224"), "Telefono")
        self.assertEqual(normalize_label("  Año   de  egreso "), "Ano de egreso")


if __name__ == "__main__":
    unittest.main()
