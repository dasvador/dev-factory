"""프롬프트 템플릿 정의.

Google Stitch 공식 가이드에 맞는 자연어 기반 템플릿.
- 자연스러운 대화체 사용
- 형용사로 분위기(vibe) 설정
- UI/UX 키워드 사용 (navigation bar, call-to-action button 등)
- 구체적인 참조 (primary button on sign-up form 등)
"""

# 화면 생성용 메인 템플릿 (자연어 기반)
SCREEN_TEMPLATE = """{screen_description}

{vibe_section}{components_section}{style_section}{interactions_section}"""

# 분위기(Vibe) 섹션 템플릿
VIBE_SECTION_TEMPLATE = """{vibe} design. """

# 컴포넌트 섹션 템플릿 (자연어)
COMPONENTS_SECTION_TEMPLATE = """Include {components_text}. """

# 스타일 섹션 템플릿 (자연어)
STYLE_SECTION_TEMPLATE = """Use {primary_color} as primary color{secondary_color_text}. {font_style_text}{button_style_text}"""

# 인터랙션 섹션 템플릿
INTERACTIONS_SECTION_TEMPLATE = """

User interactions: {interactions_text}"""

# 프로젝트 개요 템플릿
PROJECT_OVERVIEW_TEMPLATE = """{product_type}{mood_text}. {description}

"""

# 이미지 스타일 템플릿
IMAGE_STYLE_TEMPLATE = """

Image style: {image_style}"""

# 컴포넌트 타입별 자연어 설명 매핑
COMPONENT_TYPE_DESCRIPTIONS = {
    "button": "a call-to-action button",
    "input": "a text input field",
    "text_input": "a text input field",
    "card": "a card layout",
    "list": "a scrollable list",
    "image": "an image",
    "text": "text content",
    "icon": "an icon",
    "container": "a container",
    "header": "a navigation bar",
    "app_bar": "a navigation bar",
    "footer": "a bottom navigation bar",
    "bottom_nav": "a bottom navigation bar",
    "modal": "a popup dialog",
    "dialog": "a popup dialog",
    "tab": "tab navigation",
    "tabs": "tab navigation",
    "checkbox": "a checkbox",
    "radio": "radio buttons",
    "switch": "a toggle switch",
    "slider": "a slider control",
    "dropdown": "a dropdown selector",
    "select": "a dropdown selector",
    "avatar": "a profile image",
    "badge": "a notification badge",
    "divider": "a divider line",
    "progress": "a progress indicator",
    "loading": "a loading indicator",
    "snackbar": "a toast message",
    "toast": "a toast message",
    "fab": "a floating action button",
    "floating_button": "a floating action button",
    "search": "a search bar",
    "search_bar": "a search bar",
    "form": "a form",
    "table": "a data table",
    "grid": "a grid layout",
    "carousel": "an image carousel",
    "swiper": "a swipeable carousel",
    "map": "a map view",
    "video": "a video player",
    "audio": "an audio player",
    "chart": "a chart/graph",
    "calendar": "a calendar view",
    "date_picker": "a date picker",
    "time_picker": "a time picker",
}

# 레이아웃 타입별 자연어 설명
LAYOUT_TYPE_DESCRIPTIONS = {
    "stack": "vertical stack layout",
    "column": "vertical stack layout",
    "row": "horizontal row layout",
    "horizontal": "horizontal row layout",
    "grid": "grid layout",
    "list": "scrollable list",
    "scroll": "scrollable content",
    "tab": "tabbed layout",
    "drawer": "drawer navigation",
    "bottom_sheet": "bottom sheet",
}

# 분위기(Vibe) 형용사 예시
VIBE_ADJECTIVES = {
    "vibrant": "Vibrant and energetic",
    "minimalist": "Minimalist and clean",
    "warm": "Warm and inviting",
    "elegant": "Elegant and sophisticated",
    "playful": "Playful and fun",
    "professional": "Professional and trustworthy",
    "modern": "Modern and sleek",
    "classic": "Classic and timeless",
    "bold": "Bold and striking",
    "calm": "Calm and peaceful",
    "luxurious": "Luxurious and premium",
    "friendly": "Friendly and approachable",
    "tech": "Tech-forward and innovative",
    "natural": "Natural and organic",
    "dark": "Dark and moody",
}

# 색상 이름 매핑 (hex -> 자연어)
COLOR_NAME_MAP = {
    "#007AFF": "blue",
    "#5856D6": "purple",
    "#FF3B30": "red",
    "#FF9500": "orange",
    "#FFCC00": "yellow",
    "#34C759": "green",
    "#00C7BE": "teal",
    "#AF52DE": "violet",
    "#FF2D55": "pink",
    "#000000": "black",
    "#FFFFFF": "white",
    "#8E8E93": "gray",
}


def get_color_name(hex_color: str) -> str:
    """hex 색상을 자연어 이름으로 변환."""
    hex_upper = hex_color.upper()
    if hex_upper in COLOR_NAME_MAP:
        return COLOR_NAME_MAP[hex_upper]

    # 기본 색상 계열 추정
    if hex_upper.startswith("#"):
        hex_upper = hex_upper[1:]

    if len(hex_upper) == 6:
        r = int(hex_upper[0:2], 16)
        g = int(hex_upper[2:4], 16)
        b = int(hex_upper[4:6], 16)

        # 간단한 색상 계열 판단
        if r > 200 and g < 100 and b < 100:
            return "red"
        elif r < 100 and g > 200 and b < 100:
            return "green"
        elif r < 100 and g < 100 and b > 200:
            return "blue"
        elif r > 200 and g > 200 and b < 100:
            return "yellow"
        elif r > 200 and g > 100 and b < 100:
            return "orange"
        elif r > 200 and g < 100 and b > 200:
            return "purple"
        elif r > 200 and g > 200 and b > 200:
            return "light"
        elif r < 50 and g < 50 and b < 50:
            return "dark"

    return hex_color  # 변환 실패 시 원본 반환


def get_vibe_description(vibe: str) -> str:
    """분위기 키워드를 설명 문구로 변환."""
    vibe_lower = vibe.lower().strip()
    return VIBE_ADJECTIVES.get(vibe_lower, f"{vibe.capitalize()}")


def get_component_description(component_type: str) -> str:
    """컴포넌트 타입을 자연어 설명으로 변환."""
    type_lower = component_type.lower().strip()
    return COMPONENT_TYPE_DESCRIPTIONS.get(type_lower, f"a {type_lower}")
