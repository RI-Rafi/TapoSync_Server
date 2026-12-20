export default function CameraArt({ round = false, uid }) {
  const url = (id: string) => "url(#" + id + uid + ")";
  return (
    <svg className="art" viewBox="0 0 180 165" aria-hidden="true">
      <defs>
        <linearGradient id={"shell" + uid} x1="0" y1="0" x2="1" y2=".21">
          {[
            "#777c86",
            "#c7cbd0",
            "#f0f2f4",
            "#babfc8",
            "#818896",
            "#444b57",
          ].map((c, i) => (
            <stop
              key={c}
              offset={[0, 0.15, 0.37, 0.63, 0.85, 1][i]}
              stopColor={c}
            />
          ))}
        </linearGradient>
        <linearGradient id={"black" + uid} x1=".1" y1=".15" x2=".9" y2="1">
          <stop stopColor="#444754" />
          <stop offset=".35" stopColor="#16191e" />
          <stop offset=".9" stopColor="#050608" />
          <stop offset="1" stopColor="#323741" />
        </linearGradient>
        <radialGradient id={"lens" + uid} fx=".24" fy=".18">
          <stop stopColor="#a7c7f0" />
          <stop offset=".25" stopColor="#32416a" />
          <stop offset=".6" stopColor="#121528" />
          <stop offset=".81" stopColor="#151b24" />
          <stop offset="1" stopColor="#364462" />
        </radialGradient>
        <linearGradient id={"shade" + uid} x2="0" y2="1">
          <stop stopColor="#000" stopOpacity=".7" />
          <stop offset="1" stopColor="#000" stopOpacity="0" />
        </linearGradient>
        <filter id={"blur" + uid}>
          <feGaussianBlur stdDeviation="4" />
        </filter>
      </defs>
      <ellipse
        cx="97"
        cy="148"
        rx="58"
        ry="8"
        fill="black"
        opacity=".48"
        filter={url("blur")}
      />
      <g transform={round ? "translate(0 4)" : "translate(0 0)"}>
        <path
          d={
            round
              ? "M44 102L39 130C39 151 135 151 135 130L128 98Z"
              : "M43 92L43 136C43 158 135 158 135 136L135 91Z"
          }
          fill={url("shell")}
        />
        <path
          d={
            round
              ? "M44 100Q90 124 129 100L133 120Q83 140 42 118Z"
              : "M43 97Q90 120 135 96V118Q87 137 43 120Z"
          }
          fill={url("shade")}
        />
        <path
          d="M44 127 C53 145 129 144 134 126"
          fill="none"
          stroke="#737a84"
          opacity={round ? 0 : 0.5}
        />
        {round ? (
          <>
            <circle cx="87" cy="66" r="56" fill={url("shell")} />
            <ellipse
              cx="72"
              cy="64"
              rx="38"
              ry="48"
              fill={url("black")}
              stroke="#888c96"
              strokeWidth="1.6"
            />
            <ellipse
              cx="71"
              cy="64"
              rx="30"
              ry="47"
              fill="#050609"
              opacity=".63"
            />
          </>
        ) : (
          <>
            <path
              d="M42 94V58 C42 -5 136 -4 136 58V94 C136 116 42 116 42 94"
              fill={url("black")}
              stroke="#555965"
              strokeWidth=".8"
            />
            <path
              d="M44 60C44 2 108 5 107 63V94Q105 110 83 110 Q42 107 43 91Z"
              fill="#101215"
            />
            <path
              d="M42 62Q45 99 77 101Q111 104 108 47Q115 9 130 30Q137 38 137 65V99 C134 124 41 123 41 98Z"
              fill={url("shell")}
            />
          </>
        )}
        <g
          transform={
            round
              ? "translate(68 60) scale(.92 1)"
              : "translate(73 59) scale(.94 1)"
          }
        >
          <circle r="23" stroke="#454855" fill="#08090b" />
          <circle r="17" stroke="#191b21" strokeWidth="4" fill="#050607" />
          <circle r="12" fill={url("lens")} />
          <circle r="7" fill="#0a0c10" opacity=".6" />
          <circle cx="-4" cy="-5" r="2.4" fill="#ddecff" opacity=".55" />
          <circle cy="-32" r="1.6" fill="#58e8b2" />
          <circle cy="31" r="2.7" fill="#232830" />
        </g>
        <text
          x="74"
          y={round ? 134 : 129}
          fontSize="10"
          fontWeight="700"
          textAnchor="middle"
          fill="#6a717c"
        >
          tapo
        </text>
      </g>
    </svg>
  );
}
