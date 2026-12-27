// A1951: hidden stale sources are not a genuine empty store. Component
// composition only; full catalog/filter/detail integration belongs to App QA.
import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'
import StaleBanner from '../StaleBanner'

const types=(...colors)=>new Set(colors)
function ProductAreaPreview({ products, staleTypes, sourceFreshness={}, dataStale=false }) {
  const visible=products.filter(p=>!staleTypes.has(p.type))
  return (
    <div>
      <StaleBanner dataStale={dataStale} staleTypes={staleTypes} sourceFreshness={sourceFreshness}/>
      {visible.length ? <div data-testid="products">{visible.map(p=><div key={p.id}>{p.name}</div>)}</div>
        : !staleTypes.size ? <div data-testid="empty">В этой категории пока нет товаров</div> : null}
    </div>
  )
}
const products=[{id:1,type:'green',name:'Учебный старый G'},{id:2,type:'red',name:'Учебный свежий R'}]
describe('empty vs hidden stale sources',()=>{
  it('fresh populated: products, no banner',()=>{
    const r=render(<ProductAreaPreview products={products} staleTypes={types()}/>)
    expect(r.queryByTestId('products')).toBeInTheDocument()
    expect(r.queryByRole('status')).not.toBeInTheDocument()
  })
  it('fresh empty: ordinary empty state, no banner',()=>{
    const r=render(<ProductAreaPreview products={[]} staleTypes={types()}/>)
    expect(r.queryByTestId('empty')).toBeInTheDocument()
    expect(r.queryByRole('status')).not.toBeInTheDocument()
  })
  it('mixed: stale hidden, fresh remains',()=>{
    const r=render(<ProductAreaPreview products={products} staleTypes={types('green')} dataStale/>)
    expect(r.queryByText('Учебный старый G')).not.toBeInTheDocument()
    expect(r.queryByText('Учебный свежий R')).toBeInTheDocument()
    expect(r.queryByRole('status')).toHaveTextContent('Зелёные')
  })
  it('all stale: banner only, never preserved prices or genuine empty',()=>{
    const r=render(<ProductAreaPreview products={products} staleTypes={types('green','red','yellow')} dataStale/>)
    expect(r.queryByTestId('products')).not.toBeInTheDocument()
    expect(r.queryByTestId('empty')).not.toBeInTheDocument()
    expect(r.queryByRole('status')).toHaveClass('stale-banner-prominent')
  })
  it('missing stale files and genuinely empty raw list: no false zero inventory',()=>{
    const r=render(<ProductAreaPreview products={[]} staleTypes={types('green','red','yellow')} dataStale sourceFreshness={{green:{status:'missing'},red:{status:'missing'},yellow:{status:'missing'}}}/>)
    expect(r.queryByTestId('products')).not.toBeInTheDocument()
    expect(r.queryByTestId('empty')).not.toBeInTheDocument()
    expect(r.queryByRole('status')).toHaveTextContent('источник недоступен')
  })
})
